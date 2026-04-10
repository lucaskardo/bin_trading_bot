"""Phase 0 tests: all filter thresholds live in Params; live defaults unchanged.

Verifies:
1. Params has all new threshold fields with correct live defaults
2. generate_signals() uses params.eff_price_min/max (not hardcoded 0.30/0.70)
3. generate_signals() uses params.max_spread (not hardcoded 0.15)
4. selector uses params.round_trip_safety_factor (not hardcoded 1.5)
5. _ROUND_TRIP_SAFETY_FACTOR module constant is removed from selector.py
"""

import sys
import dataclasses
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


class TestParamsHasThresholdFields:
    """Live defaults must exactly match old hardcoded values."""

    def test_eff_price_min_default(self):
        from shared.params import Params
        assert Params().eff_price_min == 0.30

    def test_eff_price_max_default(self):
        from shared.params import Params
        assert Params().eff_price_max == 0.70

    def test_exec_price_min_default(self):
        from shared.params import Params
        assert Params().exec_price_min == 0.30

    def test_exec_price_max_default(self):
        from shared.params import Params
        assert Params().exec_price_max == 0.75

    def test_max_spread_default(self):
        from shared.params import Params
        assert Params().max_spread == 0.15

    def test_max_side_cost_default(self):
        from shared.params import Params
        assert Params().max_side_cost == 0.85

    def test_cheap_bucket_price_default(self):
        from shared.params import Params
        assert Params().cheap_bucket_price == 0.15

    def test_cheap_bucket_edge_min_default(self):
        from shared.params import Params
        assert Params().cheap_bucket_edge_min == 0.12

    def test_near_settlement_edge_default(self):
        from shared.params import Params
        assert Params().near_settlement_edge == 0.08

    def test_medium_settlement_edge_default(self):
        from shared.params import Params
        assert Params().medium_settlement_edge == 0.06

    def test_round_trip_safety_factor_default(self):
        from shared.params import Params
        assert Params().round_trip_safety_factor == 1.5


class TestEffPriceRespectedFromParams:
    """generate_signals() must gate on params.eff_price_min/max, not hardcoded values."""

    def _make_market(self, market_price: float, fair_value: float) -> dict:
        """Minimal market dict for a YES-side signal."""
        return {
            "ticker": "TEST-MARKET",
            "market_id": "TEST-MARKET",
            "city": "NYC",
            "target_date": "2099-12-31",
            "market_price": market_price,
            "fair_value": fair_value,
            "high_f": 75.0,        # required by value_entry no_fields check
            "low_f": 55.0,
            "open_interest": 100,
            "spread": 0.05,
            "orderbook": None,
            "target_size_usd": 100.0,
            "exchange": "polymarket",
        }

    def test_wide_params_accepts_tail_market(self):
        """With eff_price_min=0.05, a market at price=0.08 (fair=0.20) should NOT be rejected for eff_price."""
        from shared.params import Params
        import dataclasses

        wide_params = dataclasses.replace(Params(), eff_price_min=0.05, eff_price_max=0.95)

        market = self._make_market(market_price=0.08, fair_value=0.20)

        # compute_fair_value returns (fair_value, consensus_f, std_f, n_models)
        _fv_return = (0.20, 70.0, 4.0, 3)

        with patch("strategies.value_entry._hours_to_settlement", return_value=48.0), \
             patch("strategies.value_entry.compute_fair_value", return_value=_fv_return), \
             patch("strategies.value_entry.compute_forecast_confidence", return_value=0.8), \
             patch("strategies.value_entry.get_executable_price") as mock_exec:
            mock_exec.return_value = MagicMock(
                executable_price=0.08,
                is_liquid=True,
            )
            from strategies.value_entry import ValueEntryStrategy
            strat = ValueEntryStrategy()
            strat.generate_signals(
                markets=[market],
                forecasts=[],
                params=wide_params,
            )
        # Should not be rejected by eff_price filter (may still be rejected for other reasons)
        eff_rejections = strat.last_rejection_counts.get("eff_price_out_of_range", 0)
        assert eff_rejections == 0, (
            f"Wide params (eff_price_min=0.05) should not reject eff_price=0.08, "
            f"but got eff_price_out_of_range={eff_rejections}"
        )

    def test_default_params_rejects_tail_market(self):
        """With default params (eff_price_min=0.30), a market at price=0.08 IS rejected."""
        from shared.params import Params

        market = self._make_market(market_price=0.08, fair_value=0.20)
        _fv_return = (0.20, 70.0, 4.0, 3)

        with patch("strategies.value_entry._hours_to_settlement", return_value=48.0), \
             patch("strategies.value_entry.compute_fair_value", return_value=_fv_return), \
             patch("strategies.value_entry.compute_forecast_confidence", return_value=0.8), \
             patch("strategies.value_entry.get_executable_price") as mock_exec:
            mock_exec.return_value = MagicMock(
                executable_price=0.08,
                is_liquid=True,
            )
            from strategies.value_entry import ValueEntryStrategy
            strat = ValueEntryStrategy()
            strat.generate_signals(
                markets=[market],
                forecasts=[],
                params=Params(),
            )
        eff_rejections = strat.last_rejection_counts.get("eff_price_out_of_range", 0)
        assert eff_rejections >= 1, (
            "Default params (eff_price_min=0.30) should reject eff_price=0.08"
        )


class TestSelectorUsesParamsSafetyFactor:
    """selector.py must use params.round_trip_safety_factor, not hardcoded 1.5."""

    def test_no_round_trip_constant_in_selector(self):
        """_ROUND_TRIP_SAFETY_FACTOR constant must be removed from selector module."""
        import strategy_router.selector as sel
        assert not hasattr(sel, "_ROUND_TRIP_SAFETY_FACTOR"), (
            "_ROUND_TRIP_SAFETY_FACTOR must be deleted from selector.py; "
            "use params.round_trip_safety_factor instead"
        )

    def _make_signal(self, edge: float, safety_factor: float) -> tuple:
        from shared.params import Params
        import dataclasses
        from strategies.base import Signal

        params = dataclasses.replace(
            Params(),
            round_trip_safety_factor=safety_factor,
            max_positions_per_city=10,
            max_cluster_exposure_pct=1.0,
            max_city_exposure_pct=1.0,
            max_portfolio_var95_pct=1.0,
            min_kelly_fraction=0.0,  # don't filter by kelly_too_small
        )
        sig = Signal(
            strategy_name="value_entry",
            market_id="TEST-MARKET",
            ticker="TEST",
            source="polymarket",
            city="NYC",
            target_date="2099-12-31",
            side="YES",
            fair_value=0.55,
            market_price=0.50,
            executable_price=0.50,
            executable_edge=edge,
            confidence=1.0,
            is_shadow=False,
        )
        return params, sig

    def test_safety_factor_1_allows_signal_with_thin_edge(self):
        """With round_trip_safety_factor=1.0, a signal with edge == rt_cost passes gate 5b."""
        params, sig = self._make_signal(edge=0.02, safety_factor=1.0)

        with patch("strategy_router.selector.compute_round_trip_cost", return_value=0.02):
            from strategy_router.selector import select_signals
            orders = select_signals(
                signals=[sig],
                allocations={"value_entry": 1000.0},
                open_positions=[],
                bankroll=10000.0,
                params=params,
            )

        rt_rejected = [o for o in orders if o.get("reason_skipped") == "round_trip_cost"]
        assert len(rt_rejected) == 0, (
            "With round_trip_safety_factor=1.0, edge==rt_cost should pass gate 5b"
        )

    def test_safety_factor_1_5_rejects_signal_at_rt_cost(self):
        """With default round_trip_safety_factor=1.5, edge==rt_cost is rejected."""
        params, sig = self._make_signal(edge=0.02, safety_factor=1.5)

        with patch("strategy_router.selector.compute_round_trip_cost", return_value=0.02):
            from strategy_router.selector import select_signals
            orders = select_signals(
                signals=[sig],
                allocations={"value_entry": 1000.0},
                open_positions=[],
                bankroll=10000.0,
                params=params,
            )

        skipped = [o for o in orders if o.get("reason_skipped") == "round_trip_cost"]
        assert len(skipped) == 1, (
            "With round_trip_safety_factor=1.5, edge==rt_cost should be rejected"
        )
