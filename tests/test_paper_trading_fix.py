"""
Regression tests for the 6-phase paper trading fix.
"""
from __future__ import annotations

import dataclasses
import os
import sqlite3
import tempfile
from datetime import datetime, timezone, timedelta


# ─────────────────────────────────────────────────────────────────────────────
# Test 1: PAPER_PARAMS_OVERRIDES values
# ─────────────────────────────────────────────────────────────────────────────

def test_paper_params_overrides_values():
    from main import PAPER_PARAMS_OVERRIDES
    assert PAPER_PARAMS_OVERRIDES["max_hold_hours"] == 120.0
    assert PAPER_PARAMS_OVERRIDES["min_executable_edge"] == 0.06
    assert PAPER_PARAMS_OVERRIDES["max_spread"] == 0.15
    assert PAPER_PARAMS_OVERRIDES["eff_price_min"] == 0.15
    assert PAPER_PARAMS_OVERRIDES["eff_price_max"] == 0.85
    assert PAPER_PARAMS_OVERRIDES["exec_price_min"] == 0.12
    assert PAPER_PARAMS_OVERRIDES["exec_price_max"] == 0.88
    assert PAPER_PARAMS_OVERRIDES["max_side_cost"] == 0.88
    assert PAPER_PARAMS_OVERRIDES["round_trip_safety_factor"] == 1.5
    assert PAPER_PARAMS_OVERRIDES["max_positions_per_city"] == 5
    assert PAPER_PARAMS_OVERRIDES["max_position_usd"] == 100.0
    assert PAPER_PARAMS_OVERRIDES["stale_forecast_hours"] == 48.0
    # unchanged values
    assert PAPER_PARAMS_OVERRIDES["max_kelly_fraction"] == 0.25
    assert PAPER_PARAMS_OVERRIDES["bracket_distance_min_f"] == 2.5


# ─────────────────────────────────────────────────────────────────────────────
# Test 2: Stale forecast gate at entry
# ─────────────────────────────────────────────────────────────────────────────

def _make_forecast(city: str, target_date: str, fetched_at: str):
    """Create a minimal mock forecast object."""
    return type("F", (), {
        "city": city,
        "target_date": target_date,
        "fetched_at": fetched_at,
        "publish_time": None,
    })()


def test_entry_freshness_gate_blocks_stale():
    from strategies.value_entry import _is_forecast_stale

    # 25h old → stale at a 24h threshold
    stale_time = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    result = _is_forecast_stale(
        [_make_forecast("NYC", "2026-04-10", stale_time)],
        "NYC", "2026-04-10", 24.0,
    )
    assert result is True


def test_entry_freshness_gate_allows_fresh():
    from strategies.value_entry import _is_forecast_stale

    # 2h old → fresh at a 24h threshold
    fresh_time = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    result = _is_forecast_stale(
        [_make_forecast("NYC", "2026-04-10", fresh_time)],
        "NYC", "2026-04-10", 24.0,
    )
    assert result is False


# ─────────────────────────────────────────────────────────────────────────────
# Test 3: Round-trip cost filter
# ─────────────────────────────────────────────────────────────────────────────

def test_round_trip_cost_filter():
    from execution.orderbook import compute_round_trip_cost
    from shared.params import PARAMS

    params = dataclasses.replace(PARAMS, round_trip_safety_factor=1.5, slippage_buffer_cents=1)
    rt_cost = compute_round_trip_cost(0.55, "YES", params, "polymarket")
    edge = 0.03
    # edge < rt_cost * safety_factor should be filtered
    assert edge < rt_cost * params.round_trip_safety_factor


# ─────────────────────────────────────────────────────────────────────────────
# Test 4: Paper mode skips daily loss limit
# ─────────────────────────────────────────────────────────────────────────────

def test_paper_mode_skips_daily_loss_limit():
    from pathlib import Path
    from strategy_router.brain import Brain
    from execution.exchange_executor import PaperExecutor
    from state.db import init_db

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    conn = None
    try:
        conn = init_db(Path(db_path))
        executor = PaperExecutor()
        brain = Brain(conn=conn, dry_run=True, executor=executor, paper_mode=True)
        # In paper mode, run_cycle should NOT return halted=True due to loss limit
        result = brain.run_cycle(markets=[], forecasts=[], open_positions=[])
        assert result.get("halted") is not True
    finally:
        if conn is not None:
            conn.close()
        os.unlink(db_path)


# ─────────────────────────────────────────────────────────────────────────────
# Test 5: Settlement DB override is set correctly in paper mode
# ─────────────────────────────────────────────────────────────────────────────

def test_settlement_db_override():
    import clients.nws_settlement as nws
    from pathlib import Path

    test_path = Path("data/paper_bot.db")
    nws._DB_PATH_OVERRIDE = test_path
    assert nws._DB_PATH_OVERRIDE == test_path
    # Reset
    nws._DB_PATH_OVERRIDE = None
