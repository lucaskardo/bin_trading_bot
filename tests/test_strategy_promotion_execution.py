"""Tests that strategy promotion DB registry flows to live execution."""
import sqlite3
import pytest
from datetime import datetime, timezone


def _make_strategy_registry_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("""
        CREATE TABLE strategy_registry (
            name TEXT PRIMARY KEY,
            is_live INTEGER NOT NULL DEFAULT 0,
            promoted_at TEXT,
            signal_count INTEGER NOT NULL DEFAULT 0,
            hyp_pnl REAL,
            notes TEXT
        )
    """)
    conn.commit()
    return conn


class TestStrategyIsLiveFromDB:
    def test_value_entry_always_live_without_conn(self):
        from strategy_router.selector import _strategy_is_live
        assert _strategy_is_live("value_entry") is True

    def test_value_entry_always_live_with_empty_db(self):
        from strategy_router.selector import _strategy_is_live
        conn = _make_strategy_registry_conn()
        assert _strategy_is_live("value_entry", conn=conn) is True

    def test_unknown_strategy_not_live_without_conn(self):
        from strategy_router.selector import _strategy_is_live
        assert _strategy_is_live("model_release") is False

    def test_promoted_strategy_live_via_db(self):
        from strategy_router.selector import _strategy_is_live
        conn = _make_strategy_registry_conn()
        conn.execute(
            "INSERT INTO strategy_registry (name, is_live, promoted_at) VALUES (?,1,?)",
            ("model_release", datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        assert _strategy_is_live("model_release", conn=conn) is True

    def test_not_promoted_strategy_not_live_via_db(self):
        from strategy_router.selector import _strategy_is_live
        conn = _make_strategy_registry_conn()
        conn.execute(
            "INSERT INTO strategy_registry (name, is_live) VALUES (?,0)",
            ("model_release",),
        )
        conn.commit()
        assert _strategy_is_live("model_release", conn=conn) is False

    def test_missing_table_falls_back_to_hardcoded(self):
        """When strategy_registry table doesn't exist, fall back to hardcoded list."""
        from strategy_router.selector import _strategy_is_live
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        # No strategy_registry table
        assert _strategy_is_live("value_entry", conn=conn) is True
        assert _strategy_is_live("model_release", conn=conn) is False
