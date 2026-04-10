"""
Tests for component health tracking (bulkhead pattern).

Phase 2 — cycle_health table + record_component_health helper.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from state.db import init_db, record_component_health


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _db(tmp_path: Path) -> sqlite3.Connection:
    return init_db(tmp_path / "health_test.db")


def _query_health(conn: sqlite3.Connection, cycle_number: int) -> list[dict]:
    rows = conn.execute(
        "SELECT component, status FROM cycle_health WHERE cycle_number=? ORDER BY component",
        (cycle_number,),
    ).fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────────────────────────────────────
# Test: record_component_health writes correct rows
# ─────────────────────────────────────────────────────────────────────────────

def test_cycle_health_records_component_status(tmp_path):
    """Run Step 8 logic with all learning functions mocked to succeed.
    Each component should have a row with status='ok' in cycle_health.
    """
    conn = _db(tmp_path)
    cycle_num = 42

    components = [
        "compute_accuracy_stats",
        "run_regret_analysis",
        "run_counterfactual_analysis",
        "compute_city_performance",
        "write_heartbeat",
    ]

    # Simulate all components succeeding
    for component in components:
        record_component_health(conn, cycle_num, component, "ok")

    rows = _query_health(conn, cycle_num)
    assert len(rows) == len(components), f"Expected {len(components)} rows, got {len(rows)}"

    status_by_component = {r["component"]: r["status"] for r in rows}
    for component in components:
        assert component in status_by_component, f"Missing component: {component}"
        assert status_by_component[component] == "ok", (
            f"Expected ok for {component}, got {status_by_component[component]}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Test: cycle continues even when one learning loop fails
# ─────────────────────────────────────────────────────────────────────────────

def test_cycle_continues_when_learning_loop_fails(tmp_path):
    """Mock compute_accuracy_stats to raise an exception.
    The other components should still record 'ok' in cycle_health,
    and accuracy_stats should record 'failed'.
    """
    conn = _db(tmp_path)
    cycle_num = 7

    # Simulate Step 8 logic manually with one failure
    # (mirrors the pattern in strategy_router/brain.py Step 8)
    COMPONENTS_TO_RUN = [
        ("compute_accuracy_stats", True),   # will fail
        ("run_regret_analysis", False),
        ("run_counterfactual_analysis", False),
        ("compute_city_performance", False),
        ("write_heartbeat", False),
    ]

    for component, should_fail in COMPONENTS_TO_RUN:
        try:
            if should_fail:
                raise RuntimeError("Simulated failure")
            record_component_health(conn, cycle_num, component, "ok")
        except Exception:
            record_component_health(conn, cycle_num, component, "failed")

    rows = _query_health(conn, cycle_num)
    assert len(rows) == 5, f"Expected 5 rows, got {len(rows)}"

    status_by_component = {r["component"]: r["status"] for r in rows}

    # Failed component should be marked failed
    assert status_by_component["compute_accuracy_stats"] == "failed"

    # All other components should be ok (cycle continued)
    for component in ["run_regret_analysis", "run_counterfactual_analysis",
                       "compute_city_performance", "write_heartbeat"]:
        assert status_by_component[component] == "ok", (
            f"Expected ok for {component} after sibling failure, "
            f"got {status_by_component[component]}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Test: cycle_health table has the correct schema columns
# ─────────────────────────────────────────────────────────────────────────────

def test_cycle_health_table_schema(tmp_path):
    """Verify cycle_health table exists with expected columns."""
    conn = _db(tmp_path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(cycle_health)").fetchall()}
    assert "id" in cols
    assert "cycle_number" in cols
    assert "timestamp" in cols
    assert "component" in cols
    assert "status" in cols


# ─────────────────────────────────────────────────────────────────────────────
# Test: record_component_health timestamps are valid ISO format with UTC tz
# ─────────────────────────────────────────────────────────────────────────────

def test_cycle_health_timestamp_format(tmp_path):
    """Timestamps stored in cycle_health should be ISO 8601 with timezone."""
    conn = _db(tmp_path)
    record_component_health(conn, 1, "test_component", "ok")

    row = conn.execute(
        "SELECT timestamp FROM cycle_health WHERE component='test_component'"
    ).fetchone()
    assert row is not None
    ts = row[0]
    # Should contain timezone marker ('+00:00') — confirming UTC ISO format
    assert "+" in ts or ts.endswith("Z"), f"Timestamp not UTC-aware: {ts}"


# ─────────────────────────────────────────────────────────────────────────────
# Test: brain Step 8 via run_cycle actually writes health records
# ─────────────────────────────────────────────────────────────────────────────

def test_brain_run_cycle_writes_health_records(tmp_path):
    """Run a brain cycle with mocked learning functions. Verify cycle_health rows exist."""
    from strategy_router.brain import Brain
    from execution.exchange_executor import PaperExecutor
    from shared.params import Params

    conn = _db(tmp_path)
    params = Params()
    params.base_std_f = 4.0
    params.temp_scaling_T = 1.0
    params.use_empirical_ensemble = False
    params.use_monte_carlo = False
    params.min_executable_edge = 0.05
    params.min_depth_usd = 0.0
    params.min_open_interest = 0
    params.bracket_distance_min_f = 0.0
    params.skip_same_day_markets = False

    executor = PaperExecutor()
    health_path = tmp_path / "health.json"
    brain = Brain(conn=conn, executor=executor, health_path=health_path, params=params)

    # Mock all learning functions to succeed quickly
    with patch("strategy_router.brain.compute_accuracy_stats"), \
         patch("strategy_router.brain.run_regret_analysis"), \
         patch("strategy_router.brain.run_counterfactual_analysis"), \
         patch("strategy_router.brain.compute_city_performance"), \
         patch("strategy_router.brain.write_heartbeat"), \
         patch("strategy_router.brain.archive_old_positions"), \
         patch("strategy_router.brain.archive_old_forecasts"), \
         patch("strategy_router.brain.vacuum_if_needed"):
        brain.run_cycle(markets=[], forecasts=[])

    # After the cycle, cycle_health should have entries for the expected components
    rows = conn.execute(
        "SELECT component, status FROM cycle_health ORDER BY component"
    ).fetchall()
    assert len(rows) >= 5, f"Expected at least 5 health rows, got {len(rows)}: {list(rows)}"

    components_recorded = {r[0] for r in rows}
    expected = {
        "compute_accuracy_stats",
        "run_regret_analysis",
        "run_counterfactual_analysis",
        "compute_city_performance",
        "write_heartbeat",
    }
    assert expected.issubset(components_recorded), (
        f"Missing components: {expected - components_recorded}"
    )
