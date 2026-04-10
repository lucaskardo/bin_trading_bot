"""Tests for min_position_size_usd gate in selector.py and params."""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.params import Params
from strategies.base import Signal
from strategy_router.selector import select_signals


def _make_signal(
    ticker="TEST-NYC-001",
    city="NYC",
    side="YES",
    strategy_name="value_entry",
    executable_edge=0.10,
    executable_price=0.40,
    market_price=0.40,
    fair_value=0.50,
    confidence=1.0,
    effective_prob=0.60,
    effective_price=0.40,
    market_type="above",
) -> Signal:
    return Signal(
        ticker=ticker,
        market_id=ticker,
        source="polymarket",
        city=city,
        side=side,
        strategy_name=strategy_name,
        executable_edge=executable_edge,
        executable_price=executable_price,
        market_price=market_price,
        fair_value=fair_value,
        confidence=confidence,
        effective_prob=effective_prob,
        effective_price=effective_price,
        market_type=market_type,
        target_date="2026-06-01",
        high_f=75.0,
        edge=executable_edge,
    )


class TestMinPositionSize:
    def test_sub_minimum_skipped_not_pre_trade_fail(self):
        """Orders below min_position_size_usd are silently skipped, not rejected."""
        params = dataclasses.replace(
            Params(),
            min_position_size_usd=50.0,  # set high threshold
            min_executable_edge=0.05,
            round_trip_safety_factor=1.0,
        )
        sig = _make_signal(executable_edge=0.10, confidence=0.05)  # very low confidence → tiny size
        # Bankroll $100 at 3% cap = $3 max size, below $50 threshold
        orders = select_signals(
            [sig],
            allocations={"value_entry": 5.0},  # tiny budget → tiny size
            open_positions=[],
            bankroll=100.0,
            params=params,
            paper_mode=True,
        )
        assert len(orders) == 1
        order = orders[0]
        assert order["reason_skipped"] == "below_min_size", (
            f"Expected 'below_min_size', got {order['reason_skipped']!r}"
        )
        assert order["size_usd"] == 0.0

    def test_above_minimum_not_skipped(self):
        """Orders above min_position_size_usd are not skipped by the min-size gate."""
        params = dataclasses.replace(
            Params(),
            min_position_size_usd=10.0,
            min_executable_edge=0.05,
            round_trip_safety_factor=1.0,
        )
        sig = _make_signal(executable_edge=0.15, confidence=1.0)
        orders = select_signals(
            [sig],
            allocations={"value_entry": 1000.0},
            open_positions=[],
            bankroll=10000.0,
            params=params,
            paper_mode=True,
        )
        assert len(orders) == 1
        order = orders[0]
        assert order["reason_skipped"] is None, (
            f"Expected no skip, got {order['reason_skipped']!r}"
        )
        assert order["size_usd"] >= params.min_position_size_usd

    def test_min_position_size_default_is_15(self):
        """Default min_position_size_usd is 15.0."""
        params = Params()
        assert params.min_position_size_usd == 15.0

    def test_zero_kelly_still_kelly_too_small_not_below_min(self):
        """Kelly=0 path (kelly_too_small) is separate from below_min_size gate."""
        params = dataclasses.replace(
            Params(),
            min_position_size_usd=1.0,
            min_executable_edge=0.05,
            round_trip_safety_factor=1.0,
        )
        # effective_prob < effective_price means negative Kelly
        sig = _make_signal(
            executable_edge=0.10,
            effective_prob=0.30,   # below price → Kelly ≤ 0
            effective_price=0.60,
            confidence=1.0,
        )
        orders = select_signals(
            [sig],
            allocations={"value_entry": 500.0},
            open_positions=[],
            bankroll=5000.0,
            params=params,
            paper_mode=True,
        )
        assert len(orders) == 1
        # Should be kelly_too_small, not below_min_size
        assert orders[0]["reason_skipped"] == "kelly_too_small", (
            f"Expected 'kelly_too_small', got {orders[0]['reason_skipped']!r}"
        )
