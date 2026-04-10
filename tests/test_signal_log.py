"""Tests for Phase 3: signal_log table.

Verifies:
1. signal_log table is created by init_db() and _migrate_schema()
2. brain.run_cycle() writes entries for both accepted AND rejected signals
"""

import sys
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from state.db import init_db, _migrate_schema
from shared.params import PARAMS


def _make_tmp_db(tmp_path):
    db_file = tmp_path / "test.db"
    return init_db(db_file), db_file


class TestSignalLogTable:

    def test_signal_log_table_created_by_init_db(self, tmp_path):
        """init_db() must create the signal_log table."""
        conn, _ = _make_tmp_db(tmp_path)
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        assert "signal_log" in tables, f"signal_log table missing from init_db(); tables={tables}"

    def test_signal_log_table_created_by_migrate_schema(self, tmp_path):
        """_migrate_schema() must be idempotent and create signal_log if absent."""
        db_file = tmp_path / "migrated.db"
        # Start with a fully-initialized DB (has all base tables)
        conn = init_db(db_file)
        # Drop signal_log to simulate an older schema
        conn.execute("DROP TABLE IF EXISTS signal_log")
        conn.commit()

        # Verify it's gone
        tables_before = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        assert "signal_log" not in tables_before

        # Run migration — it should recreate signal_log
        _migrate_schema(conn)

        tables_after = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        assert "signal_log" in tables_after, f"signal_log not created by _migrate_schema(); tables={tables_after}"

    def test_signal_log_has_expected_columns(self, tmp_path):
        """signal_log must have the columns specified in the schema."""
        conn, _ = _make_tmp_db(tmp_path)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(signal_log)").fetchall()}
        required = {
            "id", "cycle_number", "timestamp", "city", "target_date", "ticker",
            "market_type", "fair_value", "market_price", "executable_edge", "side",
            "rejection_reason", "confidence", "consensus_f", "threshold_f",
            "eff_price", "exec_price", "strategy_name",
        }
        missing = required - cols
        assert not missing, f"signal_log missing columns: {missing}"


def _make_orders(tmp_path):
    """Build a pair of orders (one accepted, one rejected) for signal_log tests."""
    from strategies.base import Signal

    sig_accepted = Signal(
        strategy_name="value_entry",
        market_id="TEST-NYC-HIGH-2026-04-10T",
        ticker="TEST-NYC-HIGH-2026-04-10T",
        source="polymarket",
        city="NYC",
        target_date="2026-04-10",
        fair_value=0.65,
        market_price=0.50,
        executable_price=0.52,
        edge=0.15,
        executable_edge=0.13,
        confidence=0.8,
        effective_prob=0.65,
        effective_price=0.52,
        effective_edge=0.13,
        side="YES",
    )
    sig_rejected = Signal(
        strategy_name="value_entry",
        market_id="TEST-NYC-HIGH-2026-04-11T",
        ticker="TEST-NYC-HIGH-2026-04-11T",
        source="polymarket",
        city="NYC",
        target_date="2026-04-11",
        fair_value=0.60,
        market_price=0.50,
        executable_price=0.51,
        edge=0.10,
        executable_edge=0.08,
        confidence=0.7,
        effective_prob=0.60,
        effective_price=0.51,
        effective_edge=0.08,
        side="YES",
    )
    return [
        {"signal": sig_accepted, "size_usd": 50.0},
        {"signal": sig_rejected, "size_usd": 0.0, "reason_skipped": "round_trip_cost"},
    ]


class TestSignalLogWrites:

    def test_signal_log_has_accepted_entries(self, tmp_path):
        """_write_signal_log must write rows with rejection_reason IS NULL for accepted signals."""
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor

        db_file = tmp_path / "brain_test.db"
        conn = init_db(db_file)
        brain = Brain(conn=conn, params=PARAMS, executor=PaperExecutor())

        orders = _make_orders(tmp_path)
        brain._write_signal_log(conn, cycle_number=1, orders=orders)
        conn.commit()

        count = conn.execute(
            "SELECT COUNT(*) FROM signal_log WHERE rejection_reason IS NULL"
        ).fetchone()[0]
        assert count >= 1, "Expected accepted signals (rejection_reason IS NULL) in signal_log"

    def test_signal_log_has_rejected_entries(self, tmp_path):
        """_write_signal_log must write rows with rejection_reason IS NOT NULL for rejected signals."""
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor

        db_file = tmp_path / "brain_test2.db"
        conn = init_db(db_file)
        brain = Brain(conn=conn, params=PARAMS, executor=PaperExecutor())

        orders = _make_orders(tmp_path)
        brain._write_signal_log(conn, cycle_number=1, orders=orders)
        conn.commit()

        count = conn.execute(
            "SELECT COUNT(*) FROM signal_log WHERE rejection_reason IS NOT NULL"
        ).fetchone()[0]
        assert count >= 1, "Expected rejected signals (rejection_reason IS NOT NULL) in signal_log"

    def test_signal_log_fields_populated(self, tmp_path):
        """signal_log rows must have city, ticker, fair_value, etc. populated."""
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor

        db_file = tmp_path / "brain_test3.db"
        conn = init_db(db_file)
        brain = Brain(conn=conn, params=PARAMS, executor=PaperExecutor())

        orders = _make_orders(tmp_path)
        brain._write_signal_log(conn, cycle_number=5, orders=orders)
        conn.commit()

        row = conn.execute(
            "SELECT * FROM signal_log WHERE rejection_reason IS NULL LIMIT 1"
        ).fetchone()
        assert row is not None
        assert row["city"] == "NYC"
        assert row["ticker"] == "TEST-NYC-HIGH-2026-04-10T"
        assert row["fair_value"] == pytest.approx(0.65, abs=0.001)
        assert row["strategy_name"] == "value_entry"
        assert row["cycle_number"] == 5
