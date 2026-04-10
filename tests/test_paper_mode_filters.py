"""Tests for paper-mode filter relaxation via Params overrides.

Verifies:
1. Wide Params produce relaxed filtering (same effect as old paper_mode=True)
2. Default Params (live mode) behavior is UNCHANGED
3. Gate 5b uses params.round_trip_safety_factor (not a hardcoded constant)

Architecture: paper overrides are applied in run_once() via dataclasses.replace(),
not via a paper_mode flag inside generate_signals() or select_signals().
"""

import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from strategies.value_entry import ValueEntryStrategy
from shared.params import PARAMS
from shared.types import ModelForecast


def _make_market(**overrides):
    base = {
        "ticker": "TEST-NYC-HIGH-2026-04-10T",
        "city": "NYC",
        "target_date": "2026-04-10",
        "high_f": 72.0,
        "market_price": 0.50,
        "open_interest": 50,
        "spread": 0.05,
        "exchange": "polymarket",
        "orderbook": {"yes": [{"price": 0.50, "size_usd": 500}], "no": [{"price": 0.50, "size_usd": 500}]},
    }
    base.update(overrides)
    return base


def _make_forecast(city="NYC", target_date="2026-04-10", high_f=72.0):
    return ModelForecast(
        model_name="GFS",
        city=city,
        target_date=target_date,
        predicted_high_f=high_f,
        publish_time="2026-04-09T12:00:00",
    )


class TestPaperModeRelaxedFilters:

    def _make_strategy(self):
        return ValueEntryStrategy()

    # ------------------------------------------------------------------
    # Test 1: eff_price range relaxed in paper mode
    # ------------------------------------------------------------------

    def test_eff_price_tail_accepted_with_wide_params(self):
        """eff_price=0.25 passes when params.eff_price_min=0.05 (paper-profile override)."""
        strategy = self._make_strategy()
        # market_price=0.75 → side=NO → eff_market_price = 1-0.75 = 0.25 (below 0.30 live floor)
        # high_f=78.0, consensus_f=72.0 → |78-72|=6 > bracket_min=3 → bracket_too_close won't fire
        market = _make_market(market_price=0.75, high_f=78.0)
        forecast = _make_forecast()
        wide_params = replace(PARAMS, eff_price_min=0.05, eff_price_max=0.95,
                              exec_price_min=0.03, exec_price_max=0.97)

        with patch("strategies.value_entry.compute_fair_value", return_value=(0.40, 72.0, 3.0, 4)), \
             patch("strategies.value_entry.get_executable_price") as mock_exec:
            mock_exec.return_value = MagicMock(
                executable_price=0.25,
                is_liquid=True,
                depth_usd=1000.0,
            )
            strategy.generate_signals([market], [forecast], params=wide_params)

        # With wide params, eff_price 0.25 passes the filter
        counts = strategy.last_rejection_counts
        assert counts.get("eff_price_out_of_range", 0) == 0, (
            f"eff_price_out_of_range should not fire with wide params for 0.25, got {counts}"
        )

    def test_eff_price_tail_rejected_in_live_mode(self):
        """eff_price=0.25 is rejected in live mode when quick_edge is small (< 0.15).

        Monster-edge override only applies when quick_edge >= 0.15. With fair_value=0.70
        and market_price=0.75 (NO side), eff_model_prob=0.30, eff_market_price=0.25,
        quick_edge=0.05 — too small to bypass the price-range filter.
        """
        strategy = self._make_strategy()
        market = _make_market(market_price=0.75, high_f=78.0)
        forecast = _make_forecast()

        with patch("strategies.value_entry.compute_fair_value", return_value=(0.70, 72.0, 3.0, 4)), \
             patch("strategies.value_entry.get_executable_price") as mock_exec:
            mock_exec.return_value = MagicMock(
                executable_price=0.25,
                is_liquid=True,
                depth_usd=1000.0,
            )
            strategy.generate_signals([market], [forecast], params=PARAMS)

        counts = strategy.last_rejection_counts
        assert counts.get("eff_price_out_of_range", 0) >= 1, (
            f"eff_price_out_of_range should fire in live mode for 0.25 with low edge, got {counts}"
        )

    # ------------------------------------------------------------------
    # Test 2: open interest threshold relaxed in paper mode
    # ------------------------------------------------------------------

    def test_low_oi_accepted_with_wide_params(self):
        """open_interest=3 passes when params.min_open_interest=3 (paper-profile override)."""
        params = replace(PARAMS, min_open_interest=3)
        strategy = self._make_strategy()
        market = _make_market(open_interest=3)
        forecast = _make_forecast()

        with patch("strategies.value_entry.compute_fair_value", return_value=(0.65, 72.0, 3.0, 4)):
            strategy.generate_signals([market], [forecast], params=params)

        counts = strategy.last_rejection_counts
        assert counts.get("low_open_interest", 0) == 0, (
            f"low_open_interest should not fire with min_open_interest=3, got {counts}"
        )

    def test_low_oi_rejected_in_live_mode(self):
        """open_interest=3 is rejected in live mode."""
        params = replace(PARAMS, min_open_interest=20)
        strategy = self._make_strategy()
        market = _make_market(open_interest=3)
        forecast = _make_forecast()

        with patch("strategies.value_entry.compute_fair_value", return_value=(0.65, 72.0, 3.0, 4)):
            strategy.generate_signals([market], [forecast], params=params)

        counts = strategy.last_rejection_counts
        assert counts.get("low_open_interest", 0) >= 1, (
            f"low_open_interest should fire for OI=3 with live params (min_oi=20), got {counts}"
        )

    # ------------------------------------------------------------------
    # Test 3: Gate 5b safety factor in selector
    # ------------------------------------------------------------------

    def _make_signal(self, edge=0.04, price=0.50):
        """Build a minimal Signal-like object that passes Gates 1-5 but hits Gate 5b."""
        from strategies.base import Signal

        sig = MagicMock(spec=Signal)
        sig.executable_edge = edge
        sig.executable_price = price
        sig.side = "YES"
        sig.source = "polymarket"
        sig.strategy_name = "value_entry"
        sig.confidence = 0.8
        sig.city = "NYC"
        sig.target_date = "2026-04-10"
        sig.is_shadow = False  # must be False to pass Gate 1
        sig.effective_prob = 0.60
        sig.effective_price = price
        sig.effective_edge = edge
        return sig

    def test_gate5b_uses_safety_factor_from_params(self):
        """Edge=0.04 with round_trip_cost=0.035 passes Gate 5b when round_trip_safety_factor=1.0."""
        from strategy_router.selector import select_signals

        sig = self._make_signal()
        allocations = {"value_entry": 500.0}
        params = replace(PARAMS, round_trip_safety_factor=1.0)

        with patch("strategy_router.selector.compute_round_trip_cost", return_value=0.035):
            orders = select_signals([sig], allocations, [], 1000.0, params)

        # factor=1.0: 0.04 >= 0.035 * 1.0 → should NOT be rejected by Gate 5b
        not_by_rtc = [o for o in orders if o.get("reason_skipped") != "round_trip_cost"]
        assert len(not_by_rtc) >= 1, (
            f"Signal should pass Gate 5b with safety_factor=1.0, orders: {orders}"
        )

    def test_gate5b_rejects_in_live_mode(self):
        """Edge=0.04 with round_trip_cost=0.035 is rejected by Gate 5b in live mode (factor=1.5)."""
        from strategy_router.selector import select_signals

        sig = self._make_signal()
        allocations = {"value_entry": 500.0}

        with patch("strategy_router.selector.compute_round_trip_cost", return_value=0.035):
            orders = select_signals([sig], allocations, [], 1000.0, PARAMS)

        # default factor=1.5: 0.04 < 0.035 * 1.5 = 0.0525 → should be rejected
        rejected = [o for o in orders if o.get("reason_skipped") == "round_trip_cost"]
        assert len(rejected) >= 1, (
            f"Signal should be rejected by Gate 5b with default safety_factor=1.5, orders: {orders}"
        )

    # ------------------------------------------------------------------
    # Test 4: spread relaxed in paper mode
    # ------------------------------------------------------------------

    def test_wide_spread_accepted_with_wide_params(self):
        """spread=0.25 passes when params.max_spread=0.40 (paper-profile override)."""
        strategy = self._make_strategy()
        market = _make_market(spread=0.25)
        forecast = _make_forecast()
        wide_params = replace(PARAMS, max_spread=0.40)

        with patch("strategies.value_entry.compute_fair_value", return_value=(0.65, 72.0, 3.0, 4)):
            strategy.generate_signals([market], [forecast], params=wide_params)

        counts = strategy.last_rejection_counts
        assert counts.get("wide_spread", 0) == 0, (
            f"wide_spread should not fire with max_spread=0.40 for spread=0.25, got {counts}"
        )

    def test_wide_spread_rejected_in_live_mode(self):
        """spread=0.25 is rejected in live mode."""
        strategy = self._make_strategy()
        market = _make_market(spread=0.25)
        forecast = _make_forecast()

        with patch("strategies.value_entry.compute_fair_value", return_value=(0.65, 72.0, 3.0, 4)):
            strategy.generate_signals([market], [forecast], params=PARAMS)

        counts = strategy.last_rejection_counts
        assert counts.get("wide_spread", 0) >= 1, (
            f"wide_spread should fire with default params (max_spread=0.15) for spread=0.25, got {counts}"
        )
