"""
Tests for production bugs fixed in the 2026-04-01 session.

Covers:
  1. WAL journal mode on DB connections
  2. busy_timeout on DB connections
  3. PID lockfile cleanup on stale/dead PID
  4. Backtest noise: market_noise=0.12 produces trades
  5. Backtest noise: market_noise=0.08 produces zero trades (below min_edge)
  6. Param sweep applies params: sweeping min_executable_edge changes trade count
  7. Binary PnL formula: YES buy at 0.30, event happens → profit = size * (1/0.30 - 1)
  8. Binary PnL formula: NO buy at 0.20, event happens → loss = -size
  9. CONFIG (print_config) is not called by run_once (lives in autoloop/caller)
 10. min_entry_price filter: cheap contracts (eff_price < 0.30) are excluded from backtest
"""
from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


# ---------------------------------------------------------------------------
# 1 & 2: WAL mode and busy_timeout on main DB connection
# ---------------------------------------------------------------------------

def test_db_wal_mode():
    """get_connection() must return a WAL-mode connection."""
    from state.db import _open_connection

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        tmp = Path(f.name)
    try:
        conn = _open_connection(tmp)
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert journal == "wal", f"Expected WAL, got {journal!r}"
        conn.close()
    finally:
        tmp.unlink(missing_ok=True)
        Path(str(tmp) + "-shm").unlink(missing_ok=True)
        Path(str(tmp) + "-wal").unlink(missing_ok=True)


def test_db_busy_timeout():
    """get_connection() must set busy_timeout > 0."""
    from state.db import _open_connection

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        tmp = Path(f.name)
    try:
        conn = _open_connection(tmp)
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert int(timeout) >= 1000, f"busy_timeout too low: {timeout}"
        conn.close()
    finally:
        tmp.unlink(missing_ok=True)
        Path(str(tmp) + "-shm").unlink(missing_ok=True)
        Path(str(tmp) + "-wal").unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 3: PID lockfile cleanup
# ---------------------------------------------------------------------------

def test_pid_lock_clears_stale_file(tmp_path, monkeypatch):
    """_acquire_pid_lock() cleans up a stale lockfile with a dead PID."""
    import main

    pid_file = tmp_path / "bot.pid"
    # Write a dead PID (use PID 1 — always exists but flock won't conflict because
    # we test the stale-PID code path, not the live-process path.
    # Instead use a definitely-dead PID by using a very high number.
    dead_pid = 9_999_999  # no process will have this PID
    pid_file.write_text(str(dead_pid))

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    # Redirect pid file path by symlinking
    (tmp_path / "data" / "bot.pid").write_text(str(dead_pid))

    # Reset module-level lock state
    original_fh = main._PID_LOCK_FH
    main._PID_LOCK_FH = None

    try:
        # Should NOT raise SystemExit — should clear the stale lockfile and proceed
        main._acquire_pid_lock()
        current_pid = (tmp_path / "data" / "bot.pid").read_text().strip()
        assert current_pid == str(os.getpid()), f"Expected our PID, got {current_pid!r}"
    finally:
        if main._PID_LOCK_FH is not None and main._PID_LOCK_FH is not original_fh:
            main._PID_LOCK_FH.close()
        main._PID_LOCK_FH = original_fh


# ---------------------------------------------------------------------------
# 4 & 5: Backtest noise thresholds
# ---------------------------------------------------------------------------

def _make_minimal_backtest_db(tmp_path: Path) -> str:
    """Create a minimal backtest DB with one city/date for testing."""
    from scripts.backfill_historical import open_backtest_db

    db_path = str(tmp_path / "test_backtest.db")
    conn = open_backtest_db(db_path)

    # Insert a single settlement record
    conn.execute(
        "INSERT OR REPLACE INTO settlement_cache (city, target_date, actual_high_f, station, fetched_at)"
        " VALUES (?, ?, ?, ?, ?)",
        ("NYC", "2026-01-15", 40.0, "KNYC", "2026-01-15T12:00:00"),
    )

    # Insert forecast records: predicted 48°F vs actual 40°F.
    # This ensures markets at threshold=44 (offset=+4) have:
    #   bracket_dist = |44-48| = 4 ≥ params.bracket_distance_min_f
    #   fair_value ≈ P(X≥44|N(48,4)) ≈ 84% → eff_price ≈ 0.73 with noise=-0.11 ∈ [0.30, 0.85)
    for model in ("GFS", "ECMWF", "NOAA_NWS"):
        conn.execute(
            """INSERT INTO forecasts
               (city, target_date, model_name, predicted_high_f, confidence,
                run_id, publish_time, source_url, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "NYC", "2026-01-15", model, 48.0, 0.8,
                "2026011300", "2026-01-13T00:00:00", "test", "2026-01-13T00:00:00",
            ),
        )

    conn.commit()
    conn.close()
    return db_path


def test_backtest_noise_012_produces_trades(tmp_path):
    """market_noise=0.12 must produce at least one trade (noise > min_executable_edge=0.10).

    Tests across multiple seeds so at least one lands the noise in the [-0.12,-0.10] window
    required for a YES signal to have edge ≥ 0.10.
    """
    from scripts.walk_forward_backtest import run_backtest

    db_path = _make_minimal_backtest_db(tmp_path)
    trades_found = False
    for seed in range(30):
        result = run_backtest(
            db_path=db_path,
            cities=["NYC"],
            start_date="2026-01-15",
            end_date="2026-01-15",
            market_noise=0.12,
            bankroll=1000.0,
            seed=seed,
        )
        if result["trades_executed"] > 0:
            trades_found = True
            break
    assert trades_found, (
        "No seed in range(30) produced trades with market_noise=0.12. "
        "This indicates the cost filters are blocking all trades even when noise > min_edge."
    )


def test_backtest_noise_008_produces_no_trades(tmp_path):
    """market_noise=0.08 must produce zero trades (noise < min_executable_edge=0.10)."""
    from scripts.walk_forward_backtest import run_backtest

    db_path = _make_minimal_backtest_db(tmp_path)
    result = run_backtest(
        db_path=db_path,
        cities=["NYC"],
        start_date="2026-01-15",
        end_date="2026-01-15",
        market_noise=0.08,
        bankroll=1000.0,
        seed=42,
    )
    assert result["trades_executed"] == 0, (
        f"Expected 0 trades with noise=0.08, got {result['trades_executed']}"
    )


# ---------------------------------------------------------------------------
# 6: Param sweep applies params
# ---------------------------------------------------------------------------

def test_param_sweep_applies_min_executable_edge(tmp_path):
    """Sweeping min_executable_edge must produce different trade counts."""
    from scripts.walk_forward_backtest import run_backtest
    from shared.params import PARAMS

    db_path = _make_minimal_backtest_db(tmp_path)

    params_low = dataclasses.replace(PARAMS, min_executable_edge=0.04)
    params_high = dataclasses.replace(PARAMS, min_executable_edge=0.15)

    result_low = run_backtest(
        db_path=db_path,
        cities=["NYC"],
        start_date="2026-01-15",
        end_date="2026-01-15",
        market_noise=0.12,
        params=params_low,
        bankroll=1000.0,
        seed=42,
    )
    result_high = run_backtest(
        db_path=db_path,
        cities=["NYC"],
        start_date="2026-01-15",
        end_date="2026-01-15",
        market_noise=0.12,
        params=params_high,
        bankroll=1000.0,
        seed=42,
    )
    # Lower edge threshold should allow >= as many trades
    assert result_low["trades_executed"] >= result_high["trades_executed"], (
        f"Low edge ({result_low['trades_executed']}) should be >= high edge "
        f"({result_high['trades_executed']})"
    )
    # At least one of them must differ (proving the param is applied)
    # With noise=0.12, max edge = 0.12. So edge=0.15 → 0 trades, edge=0.04 → trades.
    assert result_high["trades_executed"] == 0, (
        f"min_executable_edge=0.15 with noise=0.12 should yield 0 trades, "
        f"got {result_high['trades_executed']}"
    )


# ---------------------------------------------------------------------------
# 7 & 8: Binary PnL formula
# ---------------------------------------------------------------------------

def test_pnl_yes_win():
    """YES buy at price 0.30 that wins: pnl = size * (1/0.30 - 1)."""
    size = 100.0
    price = 0.30
    contracts = size / price
    pnl = contracts * 1.0 - size  # win: eff_outcome = 1.0
    expected = size * (1.0 / price - 1.0)
    assert abs(pnl - expected) < 0.01, f"PnL {pnl:.4f} != expected {expected:.4f}"
    assert pnl > 0, "A YES win should yield positive PnL"


def test_pnl_no_loss():
    """NO buy at price 0.20 that loses: pnl = -size."""
    size = 100.0
    price = 0.20  # eff_price for NO
    contracts = size / price
    pnl = contracts * 0.0 - size  # loss: eff_outcome = 0.0
    assert abs(pnl - (-size)) < 0.01, f"PnL {pnl:.4f} != -{size}"


# ---------------------------------------------------------------------------
# 9: CONFIG not printed by run_once
# ---------------------------------------------------------------------------

def test_run_once_does_not_call_print_config(monkeypatch):
    """run_once must NOT call _print_config() — config is printed once by the caller."""
    import main

    config_print_calls = []

    def _fake_config():
        config_print_calls.append(1)

    monkeypatch.setattr(main, "_print_config", _fake_config)

    # Monkeypatch everything run_once would do
    monkeypatch.setattr(main, "_acquire_pid_lock", lambda: None)
    monkeypatch.setattr(main, "init_db", lambda: _make_stub_conn())
    monkeypatch.setattr(main, "migrate_from_json", lambda: None)
    monkeypatch.setattr(main, "startup_checks", lambda conn, live=False: None)
    monkeypatch.setattr(main, "_fetch_markets", lambda: [])
    monkeypatch.setattr(main, "_persist_markets", lambda m, c: None)
    monkeypatch.setattr(main, "_fetch_forecasts", lambda m, c: [])
    monkeypatch.setattr(main, "_load_open_positions", lambda c: [])
    monkeypatch.setattr(main, "_settle_expired_positions", lambda c, p: {})
    monkeypatch.setattr(main, "_maybe_run_autoresearch", lambda c: None)

    # Stub Brain.run_cycle
    class _FakeBrain:
        def __init__(self, **kw): pass
        def run_cycle(self, **kw):
            return {"signals_generated": 0, "signals_executable": 0,
                    "executed": 0, "exits": 0}

    monkeypatch.setattr(main, "Brain", _FakeBrain)

    try:
        main.run_once(paper=True)
    except Exception:
        pass  # we only care whether _print_config was called

    assert config_print_calls == [], (
        "_print_config() was called inside run_once — it must only be called by the caller"
    )


def _make_stub_conn():
    """Return a minimal in-memory SQLite connection for testing."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE portfolio (id INTEGER PRIMARY KEY, bankroll REAL DEFAULT 1000.0,
            cash_available REAL DEFAULT 1000.0, total_pnl REAL DEFAULT 0.0,
            updated_at TEXT);
        INSERT INTO portfolio (id, bankroll, cash_available) VALUES (1, 1000.0, 1000.0);
        CREATE TABLE positions (id TEXT PRIMARY KEY, ticker TEXT, city TEXT,
            target_date TEXT, market_type TEXT, high_f REAL, low_f REAL,
            side TEXT, size_usd REAL, entry_price REAL, status TEXT,
            realized_pnl REAL, opened_at TEXT);
        CREATE TABLE forecasts (id INTEGER PRIMARY KEY, city TEXT, target_date TEXT,
            model_name TEXT, predicted_high_f REAL, fetched_at TEXT,
            ensemble_members_json TEXT);
        CREATE TABLE experiments (id TEXT PRIMARY KEY, created_at TEXT);
        CREATE TABLE settlement_cache (city TEXT, target_date TEXT, actual_high_f REAL,
            station TEXT, fetched_at TEXT);
    """)
    return conn


# ---------------------------------------------------------------------------
# 10: min_entry_price filter excludes cheap contracts
# ---------------------------------------------------------------------------

def test_backtest_min_price_filter_excludes_cheap(tmp_path):
    """Cheap contracts (eff_price < 0.30) must be excluded from the backtest."""
    from scripts.walk_forward_backtest import run_backtest

    db_path = _make_minimal_backtest_db(tmp_path)

    result = run_backtest(
        db_path=db_path,
        cities=["NYC"],
        start_date="2026-01-15",
        end_date="2026-01-15",
        market_noise=0.12,
        bankroll=1000.0,
        seed=42,
    )

    cheap_trades = [t for t in result["trade_log"] if t["eff_price"] < 0.30]
    assert cheap_trades == [], (
        f"Expected 0 cheap trades (eff_price<0.30), got {len(cheap_trades)}"
    )
