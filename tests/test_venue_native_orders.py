"""Phase 3: Venue-native order construction tests."""
from __future__ import annotations

import types
import sys
from unittest.mock import MagicMock

import pytest

from shared.params import Params


# ---------------------------------------------------------------------------
# Test 1 — Tick size correctness
# ---------------------------------------------------------------------------

def test_tick_size_normal_price_is_001():
    """Prices in [0.05, 0.95] should use 0.01 tick size."""
    from execution.exchange_executor import _get_tick_size
    assert _get_tick_size(0.50) == 0.01
    assert _get_tick_size(0.05) == 0.01
    assert _get_tick_size(0.95) == 0.01
    assert _get_tick_size(0.30) == 0.01
    assert _get_tick_size(0.75) == 0.01


def test_tick_size_near_zero_is_0001():
    """Prices < 0.05 should use 0.001 tick size."""
    from execution.exchange_executor import _get_tick_size
    assert _get_tick_size(0.04) == 0.001
    assert _get_tick_size(0.01) == 0.001
    assert _get_tick_size(0.001) == 0.001
    assert _get_tick_size(0.049) == 0.001


def test_tick_size_near_one_is_0001():
    """Prices > 0.95 should use 0.001 tick size."""
    from execution.exchange_executor import _get_tick_size
    assert _get_tick_size(0.96) == 0.001
    assert _get_tick_size(0.99) == 0.001
    assert _get_tick_size(0.951) == 0.001


def test_tick_rounding_uses_dynamic_tick_for_extreme_price():
    """A price near extreme (0.03) should be rounded to 0.001 tick, not 0.01."""
    # Without dynamic tick: round(0.03 / 0.01) * 0.01 = 0.03 (same)
    # But 0.003 would round differently
    # Key test: price 0.033 rounds to 0.033 with 0.001 tick, but 0.03 with 0.01 tick
    from execution.exchange_executor import _get_tick_size

    price = 0.033
    tick = _get_tick_size(price)
    assert tick == 0.001, f"Price {price} < 0.05 should use 0.001 tick, got {tick}"

    rounded_dynamic = round(round(price / tick) * tick, 4)
    rounded_static = round(round(price / 0.01) * 0.01, 2)

    # With 0.001 tick: 0.033 rounds to 0.033
    # With 0.01 tick: 0.033 rounds to 0.03
    assert abs(rounded_dynamic - 0.033) < 1e-6, (
        f"Dynamic tick rounding of 0.033 should be 0.033, got {rounded_dynamic}"
    )
    assert abs(rounded_static - 0.03) < 1e-6, (
        f"Static 0.01 tick rounding of 0.033 should be 0.03, got {rounded_static}"
    )


# ---------------------------------------------------------------------------
# Test 2 — Round-trip edge rejection
# ---------------------------------------------------------------------------

def test_compute_round_trip_cost_exists():
    """compute_round_trip_cost must exist in execution/orderbook.py."""
    from execution.orderbook import compute_round_trip_cost
    assert callable(compute_round_trip_cost)


def test_round_trip_cost_polymarket():
    """Round-trip cost for Polymarket must include entry + exit fees."""
    from execution.orderbook import compute_round_trip_cost
    from shared.params import Params

    p = Params()
    # Entry fee + exit fee + slippage × 2 should be positive and < 0.20 for typical prices
    cost = compute_round_trip_cost(price=0.50, side="YES", params=p, exchange="polymarket")
    assert cost > 0, "Round-trip cost must be positive"
    assert cost < 0.20, f"Round-trip cost of {cost} is implausibly high for price=0.50"


def test_round_trip_cost_kalshi():
    """Round-trip cost for Kalshi includes 2× taker fee + slippage."""
    from execution.orderbook import compute_round_trip_cost
    from shared.params import Params

    p = Params()
    cost = compute_round_trip_cost(price=0.50, side="YES", params=p, exchange="kalshi")
    assert cost > 0


def test_signal_with_insufficient_edge_rejected_by_selector():
    """A signal with edge < round_trip_cost * 1.5 must be rejected."""
    from strategy_router.selector import select_signals
    from strategies.base import Signal
    from datetime import datetime, timezone, timedelta

    td = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")

    # Edge = 3%, round-trip cost ≈ 2-4% for typical Polymarket market
    # With 1.5x safety factor, need edge >= 1.5 * cost ≈ 3-6%
    # So a 3% edge signal should be borderline/rejected
    low_edge_signal = Signal(
        strategy_name="value_entry",
        market_id="mkt1",
        ticker="KXHIGH-NYC-75",
        source="polymarket",
        city="NYC",
        target_date=td,
        market_type="above",
        high_f=75.0,
        market_price=0.50,
        fair_value=0.53,       # 3% raw edge
        executable_price=0.51,
        edge=0.03,
        executable_edge=0.02,  # very small after fees
        effective_prob=0.53,
        effective_price=0.51,
        effective_edge=0.02,
        confidence=0.8,
        consensus_f=80.0,
        agreement=2.0,
        n_models=3,
        side="YES",
        execution_depth_usd=200.0,
    )

    params = Params()
    params.min_executable_edge = 0.01  # low threshold so only round-trip check blocks it

    result = select_signals(
        signals=[low_edge_signal],
        allocations={"value_entry": 500.0},
        open_positions=[],
        bankroll=10000.0,
        params=params,
        paper_mode=False,
    )

    # Result should be empty (rejected) or the signal's size should be 0
    if result:
        assert result[0].get("size_usd", 0) == 0, (
            f"Low-edge signal should be rejected by round-trip cost gate, "
            f"but got size_usd={result[0].get('size_usd')}"
        )


def test_signal_with_sufficient_edge_accepted_by_selector():
    """A signal with edge >= round_trip_cost * 1.5 must pass the round-trip gate."""
    from strategy_router.selector import select_signals
    from strategies.base import Signal
    from datetime import datetime, timezone, timedelta

    td = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")

    # Edge = 10%, round-trip cost ≈ 2-4% → 10% >> 1.5 * cost → should pass
    high_edge_signal = Signal(
        strategy_name="value_entry",
        market_id="mkt1",
        ticker="KXHIGH-NYC-75",
        source="polymarket",
        city="NYC",
        target_date=td,
        market_type="above",
        high_f=75.0,
        market_price=0.40,
        fair_value=0.55,       # 15% raw edge
        executable_price=0.42,
        edge=0.15,
        executable_edge=0.13,
        effective_prob=0.55,
        effective_price=0.42,
        effective_edge=0.13,
        confidence=0.8,
        consensus_f=80.0,
        agreement=2.0,
        n_models=3,
        side="YES",
        execution_depth_usd=200.0,
    )

    params = Params()
    params.min_executable_edge = 0.01

    result = select_signals(
        signals=[high_edge_signal],
        allocations={"value_entry": 500.0},
        open_positions=[],
        bankroll=10000.0,
        params=params,
        paper_mode=False,
    )

    assert result, "High-edge signal should not be rejected by round-trip cost gate"
    assert result[0].get("size_usd", 0) > 0, (
        f"High-edge signal should have positive size_usd, got {result[0].get('size_usd')}"
    )
