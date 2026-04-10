"""Tests that learning queries fence pre-quarantine sidecar contamination.

Each test:
  1. Inserts a quarantined sidecar with quarantine_start_at = FENCE
  2. Inserts data that straddles the fence (one pre, one post)
  3. Calls the relevant learning function
  4. Asserts only post-fence data influences the result
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from tests.helpers.factories import make_db, make_settlement, make_position


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

FENCE = "2026-04-10T00:00:00+00:00"
PRE   = "2026-04-09T00:00:00+00:00"   # opened_at before fence
POST  = "2026-04-11T00:00:00+00:00"   # opened_at after fence
SIDECAR = "test_quarantined_sidecar"

# Cycle numbers: pre < fence-crossing < post
CYCLE_PRE  = 100
CYCLE_POST = 200


def _insert_sidecar(conn: sqlite3.Connection) -> None:
    """Register SIDECAR with quarantine_start_at = FENCE."""
    conn.execute(
        "INSERT OR REPLACE INTO sidecar_stages "
        "(name, stage, quarantine_start_at, updated_at) VALUES (?,?,?,?)",
        (SIDECAR, "SHADOW", FENCE, FENCE),
    )
    conn.commit()


def _insert_cycle_ledger(conn: sqlite3.Connection) -> None:
    """Insert two cycle_ledger rows so the fence resolves to CYCLE_POST."""
    # Pre-fence cycle
    conn.execute(
        "INSERT OR IGNORE INTO cycle_ledger "
        "(cycle_id, cycle_number, run_type, status, code_version, params_hash, params_snapshot, started_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        ("cid-pre", CYCLE_PRE, "paper", "closed", "v1", "h1", "{}", PRE),
    )
    # Post-fence cycle
    conn.execute(
        "INSERT OR IGNORE INTO cycle_ledger "
        "(cycle_id, cycle_number, run_type, status, code_version, params_hash, params_snapshot, started_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        ("cid-post", CYCLE_POST, "paper", "closed", "v1", "h1", "{}", POST),
    )
    conn.commit()


def _insert_signal_log(
    conn: sqlite3.Connection,
    *,
    signal_uid: str,
    cycle_number: int,
    strategy_name: str = SIDECAR,
    ticker: str | None = None,
    city: str = "NYC",
    target_date: str = "2026-06-01",
    threshold_f: float = 80.0,
    source_env: str = "paper",
) -> int:
    """Insert a signal_log row; returns its id."""
    ticker = ticker or f"T-{signal_uid}"
    conn.execute(
        """INSERT INTO signal_log
           (cycle_number, timestamp, city, target_date, ticker, market_type,
            fair_value, market_price, executable_edge, side, rejection_reason,
            confidence, strategy_name, source_env, signal_uid, decision_margin,
            threshold_f)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            cycle_number, datetime.now(timezone.utc).isoformat(),
            city, target_date, ticker, "above",
            0.55, 0.45, 0.10, "YES", None, 0.7,
            strategy_name, source_env, signal_uid, 0.05, threshold_f,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT id FROM signal_log WHERE signal_uid=?", (signal_uid,)).fetchone()
    return row[0]


# ---------------------------------------------------------------------------
# FIX 1 — run_counterfactual_analysis must exclude pre-quarantine signals
# ---------------------------------------------------------------------------

def test_regret_log_excludes_pre_quarantine_signals(tmp_path):
    """Pre-fence signal_log rows from a quarantined sidecar must not enter regret_log."""
    conn = make_db(tmp_path)
    _insert_sidecar(conn)
    _insert_cycle_ledger(conn)

    # Settlement: actual 76, threshold 80 → YES would LOSE (76 < 80)
    make_settlement(conn, city="NYC", target_date="2026-06-01", actual_high_f=76.0)

    pre_id  = _insert_signal_log(conn, signal_uid="uid-pre",  cycle_number=CYCLE_PRE)
    post_id = _insert_signal_log(conn, signal_uid="uid-post", cycle_number=CYCLE_POST)

    from learning.loops import run_counterfactual_analysis
    run_counterfactual_analysis(conn)

    regret_ids = {r[0] for r in conn.execute("SELECT signal_log_id FROM regret_log").fetchall()}

    assert pre_id not in regret_ids,  "pre-fence signal must be excluded from regret_log"
    assert post_id in regret_ids,     "post-fence signal must be included in regret_log"


# ---------------------------------------------------------------------------
# FIX 2 — near_settlement_edge simulation must exclude pre-quarantine positions
# ---------------------------------------------------------------------------

def test_near_settlement_edge_sim_excludes_pre_quarantine(tmp_path):
    """evolve_params near_settlement_edge simulation must not count pre-fence positions."""
    conn = make_db(tmp_path)
    _insert_sidecar(conn)

    # 10 pre-fence positions from quarantined sidecar with:
    #   edge=0.11 → falls in marginal window [0.10, 0.12) when simulating threshold move
    #   lead_hours=2.0 < 6 → triggers near_settlement bucket in _simulate_param_pnl
    # Without the fix: 10 marginal rows → result != baseline_pnl
    # With the fix:    0 marginal rows → len < 3 → result == baseline_pnl
    for i in range(10):
        make_position(
            conn,
            strategy_name=SIDECAR,
            status="WON",
            realized_pnl=5.0,
            edge_at_entry=0.11,
            lead_hours_at_entry=2.0,
            source_env="paper",
            opened_at=PRE,
        )

    # Enough "clean" positions for baseline (doesn't matter for this test, but needed)
    for i in range(10):
        make_position(conn, strategy_name="value_entry", status="WON",
                      realized_pnl=0.50, edge_at_entry=0.08,
                      source_env="paper", opened_at=POST)

    from learning.loops import _simulate_param_pnl

    # Build minimal baseline_rows from the clean positions
    baseline_rows = conn.execute(
        "SELECT realized_pnl FROM positions WHERE strategy_name='value_entry'"
        " AND status='WON'"
    ).fetchall()
    baseline_pnl = sum(float(r["realized_pnl"]) for r in baseline_rows) / max(1, len(baseline_rows))

    # Simulate near_settlement_edge moving from 0.12 → 0.10 (marginal window [0.10, 0.12))
    # The 10 pre-fence positions at edge=0.11 fall in this window.
    result = _simulate_param_pnl(conn, "near_settlement_edge", 0.12, 0.10, baseline_rows)

    # With fence: no qualifying marginal rows → returns baseline_pnl
    assert abs(result - baseline_pnl) < 1e-9, (
        f"near_settlement_edge sim must return baseline ({baseline_pnl:.4f}) "
        f"when all marginal positions are pre-quarantine, got {result:.4f}"
    )


# ---------------------------------------------------------------------------
# FIX 3 — _simulate_threshold must exclude pre-quarantine positions
# ---------------------------------------------------------------------------

def test_simulate_threshold_excludes_pre_quarantine(tmp_path):
    """_simulate_threshold must not count positions from a quarantined pre-fence sidecar."""
    conn = make_db(tmp_path)
    _insert_sidecar(conn)

    # 10 pre-fence positions with edge_at_entry in [0.10, 0.20)
    for i in range(10):
        make_position(
            conn,
            strategy_name=SIDECAR,
            status="WON",
            realized_pnl=5.0,
            edge_at_entry=0.15,
            source_env="paper",
            opened_at=PRE,
        )

    from learning.loops import _simulate_threshold

    # Simulate min_executable_edge moving from 0.12 → 0.10; marginal window [0.10, 0.12)
    # The 10 pre-fence positions have edge=0.15, outside [0.10,0.12) so they wouldn't matter.
    # Use a window that DOES cover 0.15: [0.12, 0.20).
    result = _simulate_threshold(conn, "edge_at_entry", 0.12, 0.20, baseline_pnl=0.5)

    # With fence: no qualifying rows → returns baseline_pnl
    assert abs(result - 0.5) < 1e-9, (
        f"_simulate_threshold must return baseline (0.5) when all marginal rows "
        f"are pre-quarantine, got {result:.4f}"
    )


# ---------------------------------------------------------------------------
# FIX 4 — compute_loss_autopsy inner query must exclude pre-quarantine positions
# ---------------------------------------------------------------------------

def test_loss_autopsy_inner_query_excludes_pre_quarantine(tmp_path):
    """loss_autopsy's AVG(edge_at_entry) sub-query must fence pre-quarantine positions."""
    conn = make_db(tmp_path)
    _insert_sidecar(conn)

    # Pre-seed city_performance row so UPDATE at line 811 has a target row.
    conn.execute(
        "INSERT OR REPLACE INTO city_performance "
        "(city, n_trades, win_rate, avg_pnl, recommended_min_edge, computed_at) "
        "VALUES ('NYC', 0, 0.5, 0.0, 0.0, ?)",
        (datetime.now(timezone.utc).isoformat(),),
    )
    conn.commit()

    # 5 pre-fence LOST positions from quarantined sidecar in NYC:
    #   edge=0.90 → classified "other" (> 0.05), won't inflate thin_edge pct
    #   BUT: these still appear in inner query AVG if not fenced
    for i in range(5):
        make_position(
            conn,
            city="NYC",
            strategy_name=SIDECAR,
            status="LOST",
            realized_pnl=-1.0,
            edge_at_entry=0.90,
            model_spread_f=1.0,
            source_env="paper",
            opened_at=PRE,
        )

    # 5 post-fence LOST from value_entry in NYC, edge=0.03 → classified "thin_edge"
    # pct(thin_edge) = 5/10 = 0.5 > 0.4, len=5 ≥ 5 → triggers inner AVG query
    for i in range(5):
        make_position(
            conn,
            city="NYC",
            strategy_name="value_entry",
            status="LOST",
            realized_pnl=-1.0,
            edge_at_entry=0.03,
            model_spread_f=1.0,
            source_env="paper",
            opened_at=POST,
        )

    from learning.loops import compute_loss_autopsy
    compute_loss_autopsy(conn)

    row = conn.execute(
        "SELECT recommended_min_edge FROM city_performance WHERE city='NYC'"
    ).fetchone()

    # Without fix on inner query:
    #   AVG(edge) = (0.90*5 + 0.03*5)/10 = 0.465 → new_min = 0.465 * 1.3 = 0.605
    # With fix on inner query:
    #   AVG(edge) = 0.03 (only post-fence positions) → new_min = 0.03 * 1.3 = 0.039
    recommended = float(row[0]) if row and row[0] else 0.0
    assert recommended < 0.10, (
        f"recommended_min_edge should be ~0.039 (fenced) not {recommended:.3f} (unfenced ~0.605)"
    )


# ---------------------------------------------------------------------------
# FIX 5 — strategy_factory._load_trades must exclude pre-quarantine positions
# ---------------------------------------------------------------------------

def test_load_trades_excludes_pre_quarantine(tmp_path):
    """_load_trades must not return WON/LOST positions from a pre-fence quarantined sidecar."""
    conn = make_db(tmp_path)
    _insert_sidecar(conn)

    # 3 pre-fence WON positions from quarantined sidecar
    for i in range(3):
        make_position(
            conn,
            strategy_name=SIDECAR,
            status="WON",
            realized_pnl=1.0,
            source_env="paper",
            opened_at=PRE,
        )

    # 3 post-fence WON positions from value_entry (clean)
    for i in range(3):
        make_position(
            conn,
            strategy_name="value_entry",
            status="WON",
            realized_pnl=1.0,
            source_env="paper",
            opened_at=POST,
        )

    from learning.strategy_factory import _load_trades
    trades = _load_trades(conn)

    sidecar_trades = [t for t in trades if t.get("strategy_name") == SIDECAR
                      or t.get("opened_at", POST) < FENCE]

    # Since _load_trades doesn't return strategy_name, check count:
    # With fence: only 3 clean trades; without fence: 6 trades
    assert len(trades) == 3, (
        f"_load_trades should return 3 (clean) trades, got {len(trades)} "
        f"(extra likely pre-quarantine rows)"
    )
