"""
Tests for scripts/wipe_bot_data.py

All tests use a temporary DB so they never touch data/paper_bot.db.
"""

import os
import sqlite3
from pathlib import Path

import pytest

# Make scripts/ importable
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from scripts.wipe_bot_data import (
    BLACKLIST,
    WHITELIST,
    dry_run,
    execute_wipe,
    run_safety_checks,
    _row_count,
    _get_tables,
)
from state.audit import init_audit_table


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    return conn


def _make_wipe_db(path: Path) -> sqlite3.Connection:
    """
    Create a DB with every table the wipe script references:
    all WHITELIST tables + all BLACKLIST tables, with minimal schemas.
    """
    conn = _open(path)

    # --- Whitelist tables ---
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS forecasts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city TEXT NOT NULL,
            target_date TEXT NOT NULL,
            model_name TEXT NOT NULL,
            predicted_high_f REAL
        );

        CREATE TABLE IF NOT EXISTS settlement_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city TEXT NOT NULL,
            target_date TEXT NOT NULL,
            actual_high_f REAL
        );

        CREATE TABLE IF NOT EXISTS markets (
            id TEXT PRIMARY KEY,
            ticker TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS portfolio (
            id INTEGER PRIMARY KEY,
            bankroll REAL NOT NULL,
            cash_available REAL NOT NULL
        );
    """)

    # Audit table via canonical helper
    init_audit_table(conn)

    # Seed portfolio row (singleton id=1)
    conn.execute(
        "INSERT OR IGNORE INTO portfolio (id, bankroll, cash_available) VALUES (1, 99999.0, 99999.0)"
    )

    # Seed preserved tables with a couple of rows so we can verify they survive
    conn.execute(
        "INSERT INTO forecasts (city, target_date, model_name, predicted_high_f) VALUES ('NYC','2026-06-01','GFS',75.0)"
    )
    conn.execute(
        "INSERT INTO settlement_cache (city, target_date, actual_high_f) VALUES ('NYC','2026-06-01',74.0)"
    )
    conn.execute(
        "INSERT OR IGNORE INTO markets (id, ticker) VALUES ('m1', 'KXHIGHNY-2026-06-01')"
    )

    # --- Blacklist tables (minimal schema) ---
    blacklist_ddl = """
        CREATE TABLE IF NOT EXISTS positions          (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS signal_log         (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS predictions        (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS regret_log         (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS daily_pnl          (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS opportunity_audit  (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS cycle_ledger       (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS component_health   (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS decision_audit     (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS experiments        (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS promoted_params    (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS param_versions     (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS sidecar_stages     (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS strategy_registry  (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS strategy_metrics   (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS forecast_residuals (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS accuracy_stats     (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS confidence_calibration (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS city_performance   (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS city_correlations  (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS correlation_matrix (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS loss_autopsy       (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS entry_verification (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS edge_decay_params  (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS drift_stream_state (id INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS execution_observations (id INTEGER PRIMARY KEY, data TEXT);
    """
    conn.executescript(blacklist_ddl)

    # Seed a few blacklist rows so wipe actually has something to delete
    for t in ["positions", "predictions", "signal_log", "cycle_ledger"]:
        conn.execute(f"INSERT INTO {t} (data) VALUES ('seed_row')")

    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_dry_run_makes_no_changes(self, tmp_path):
        db_path = tmp_path / "test.db"
        conn = _make_wipe_db(db_path)

        before_positions = _row_count(conn, "positions")
        before_forecasts = _row_count(conn, "forecasts")
        before_bankroll = conn.execute(
            "SELECT bankroll FROM portfolio WHERE id=1"
        ).fetchone()[0]

        rc = dry_run(conn, tmp_path, env={})

        # No rows changed
        assert _row_count(conn, "positions") == before_positions
        assert _row_count(conn, "forecasts") == before_forecasts
        assert conn.execute(
            "SELECT bankroll FROM portfolio WHERE id=1"
        ).fetchone()[0] == before_bankroll

        conn.close()

    def test_dry_run_prints_blacklist_with_row_counts(self, tmp_path, capsys):
        db_path = tmp_path / "test.db"
        conn = _make_wipe_db(db_path)

        dry_run(conn, tmp_path, env={})
        out = capsys.readouterr().out

        assert "WILL BE WIPED" in out
        assert "positions" in out
        assert "predictions" in out
        # Row counts visible (positions has 1 seed row)
        assert "1" in out

        conn.close()


class TestExecute:
    def _setup(self, tmp_path):
        db_path = tmp_path / "paper_bot.db"
        conn = _make_wipe_db(db_path)
        return conn, db_path

    def test_execute_clears_blacklisted_tables_only(self, tmp_path):
        conn, db_path = self._setup(tmp_path)
        assert _row_count(conn, "positions") > 0

        execute_wipe(conn, db_path, tmp_path, env={})

        for t in BLACKLIST:
            assert _row_count(conn, t) == 0, f"{t} should be empty after wipe"

        conn.close()

    def test_execute_preserves_whitelist_tables(self, tmp_path):
        conn, db_path = self._setup(tmp_path)

        # Exclude portfolio (reset) and system_audit_log (wipe adds a row there)
        skip = {"portfolio", "system_audit_log"}
        before = {t: _row_count(conn, t) for t in WHITELIST if t not in skip}
        execute_wipe(conn, db_path, tmp_path, env={})

        for t in WHITELIST:
            if t in skip:
                continue
            assert _row_count(conn, t) == before[t], (
                f"{t} row count changed — whitelist table must be preserved"
            )

        conn.close()

    def test_execute_preserves_system_audit_log(self, tmp_path):
        """system_audit_log must survive the wipe (Phase 0 audit history)."""
        conn, db_path = self._setup(tmp_path)

        # Write a pre-existing audit row
        from state.audit import write_audit_event
        write_audit_event(conn, actor="test", action="pre_wipe_event")
        before_count = _row_count(conn, "system_audit_log")
        assert before_count >= 1

        execute_wipe(conn, db_path, tmp_path, env={})

        after_count = _row_count(conn, "system_audit_log")
        # Wipe adds one more audit row, so count should increase
        assert after_count > before_count, (
            "system_audit_log lost rows — audit history must be preserved"
        )

        conn.close()

    def test_execute_resets_portfolio(self, tmp_path):
        conn, db_path = self._setup(tmp_path)

        # Seed non-50k values
        conn.execute(
            "UPDATE portfolio SET bankroll=12345.0, cash_available=9876.0 WHERE id=1"
        )
        conn.commit()

        execute_wipe(conn, db_path, tmp_path, env={})

        row = conn.execute(
            "SELECT bankroll, cash_available FROM portfolio WHERE id=1"
        ).fetchone()
        assert float(row[0]) == 50000.0
        assert float(row[1]) == 50000.0

        conn.close()

    def test_execute_writes_wipe_audit_row(self, tmp_path):
        conn, db_path = self._setup(tmp_path)
        before_audit = _row_count(conn, "system_audit_log")

        execute_wipe(conn, db_path, tmp_path, reason="test wipe", env={})

        after_audit = _row_count(conn, "system_audit_log")
        assert after_audit == before_audit + 1

        row = conn.execute(
            "SELECT actor, action, reason FROM system_audit_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row["actor"] == "human:lucas"
        assert row["action"] == "wipe_executed"
        assert row["reason"] == "test wipe"

        conn.close()


class TestSafetyRefusals:
    def _setup(self, tmp_path):
        db_path = tmp_path / "paper_bot.db"
        conn = _make_wipe_db(db_path)
        return conn, db_path

    def test_execute_refuses_without_i_understand(self, tmp_path):
        """CLI --execute without --i-understand must exit 1."""
        import subprocess
        result = subprocess.run(
            [sys.executable, "scripts/wipe_bot_data.py", "--execute"],
            capture_output=True,
            text=True,
            cwd=str(Path(__file__).parent.parent),
            env={**os.environ, "AUTO_PROMOTION_ENABLED": ""},
        )
        assert result.returncode != 0

    def test_execute_refuses_when_kill_switch_disabled(self, tmp_path):
        """run_safety_checks returns error when AUTO_PROMOTION_ENABLED=true."""
        conn, db_path = self._setup(tmp_path)

        env = {"AUTO_PROMOTION_ENABLED": "true"}
        problems = run_safety_checks(conn, tmp_path, env=env)

        assert any("AUTO_PROMOTION_ENABLED" in p for p in problems), (
            f"Expected kill-switch error in: {problems}"
        )

        # execute_wipe should raise
        with pytest.raises(RuntimeError, match="AUTO_PROMOTION_ENABLED"):
            execute_wipe(conn, db_path, tmp_path, env=env)

        conn.close()
