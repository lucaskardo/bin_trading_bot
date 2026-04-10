"""Phase 2a tests: rejection funnel stored in cycle_history.

Verifies:
1. cycle_history has rejection_breakdown_json column (via migration)
2. _write_cycle_metrics stores rejection data from summary dict
3. brain.run_cycle() returns cycle_rejection_counts in its summary dict
"""

import sys
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


class TestRejectionColumnInDB:

    def test_cycle_history_has_rejection_column(self, tmp_path):
        """After init_db, cycle_history must have rejection_breakdown_json column."""
        from state.db import init_db

        conn = init_db(tmp_path / "test.db")
        cols = {row[1] for row in conn.execute("PRAGMA table_info(cycle_history)").fetchall()}
        assert "rejection_breakdown_json" in cols, (
            f"rejection_breakdown_json missing from cycle_history columns: {cols}"
        )

    def test_write_cycle_metrics_stores_rejections(self, tmp_path):
        """_write_cycle_metrics must store rejection_counts from summary into the DB."""
        from state.db import init_db
        from main import _write_cycle_metrics

        conn = init_db(tmp_path / "test.db")
        summary = {
            "markets_fetched": 50,
            "forecasts_fetched": 30,
            "signals_generated": 10,
            "signals_executable": 3,
            "executed": 2,
            "exits": 0,
            "rejection_counts": {
                "eff_price_out_of_range": 20,
                "wide_spread": 8,
                "edge_below_threshold": 15,
            },
        }

        _write_cycle_metrics(conn, summary, cycle_number=1)

        row = conn.execute(
            "SELECT rejection_breakdown_json FROM cycle_history ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None, "No row written to cycle_history"
        assert row[0] is not None, "rejection_breakdown_json is NULL — should store JSON"
        data = json.loads(row[0])
        assert data.get("eff_price_out_of_range") == 20
        assert data.get("wide_spread") == 8

    def test_write_cycle_metrics_handles_missing_rejections(self, tmp_path):
        """_write_cycle_metrics must not crash when summary has no rejection_counts."""
        from state.db import init_db
        from main import _write_cycle_metrics

        conn = init_db(tmp_path / "test.db")
        summary = {
            "markets_fetched": 10,
            "signals_generated": 2,
            "executed": 1,
            "exits": 0,
        }
        _write_cycle_metrics(conn, summary, cycle_number=1)
        row = conn.execute("SELECT id FROM cycle_history").fetchone()
        assert row is not None


class TestBrainReturnsRejectionCounts:

    def test_run_cycle_returns_rejection_counts(self, tmp_path):
        """brain.run_cycle() must include 'cycle_rejection_counts' in its return dict."""
        from strategy_router.brain import Brain
        from state.db import init_db

        conn = init_db(tmp_path / "test.db")
        brain = Brain(conn=conn, dry_run=True)
        # Run with empty markets and forecasts — minimal cycle, no HTTP calls
        result = brain.run_cycle(markets=[], forecasts=[])

        assert "cycle_rejection_counts" in result, (
            f"run_cycle() return dict must contain 'cycle_rejection_counts', got keys: {list(result.keys())}"
        )
        counts = result["cycle_rejection_counts"]
        assert isinstance(counts, dict), "cycle_rejection_counts must be a dict"
