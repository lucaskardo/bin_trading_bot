"""Tests for Phase 6: depth-proportional slippage + bankroll floor."""
import pytest
from datetime import datetime, timezone
from execution.exchange_executor import PaperExecutor
from shared.params import Params


class TestDepthProportionalSlippage:
    def test_large_order_relative_to_depth_has_higher_impact(self):
        """Large order relative to depth should have higher market impact than small order."""
        executor = PaperExecutor()
        price = 0.50

        # Large order = full depth
        result_large = executor.place_order("TKR", "YES", 100.0, price, depth_usd=100.0)
        # Small order = 1% of depth
        result_small = executor.place_order("TKR", "YES", 1.0, price, depth_usd=100.0)

        slip_large = result_large["slippage"]
        slip_small = result_small["slippage"]
        assert slip_large > slip_small, "Large order should have higher slippage"

    def test_no_depth_info_uses_default_impact(self):
        """Without depth info, market_impact = 0.015."""
        executor = PaperExecutor()
        result = executor.place_order("TKR", "YES", 50.0, 0.50, depth_usd=None)
        # slippage = base_spread + 0.015
        expected_min = 0.005 + 0.015  # min base_spread + default impact
        assert result["slippage"] >= expected_min - 0.001

    def test_fill_price_never_exceeds_099(self):
        """Fill price should be capped at 0.99."""
        executor = PaperExecutor()
        # Very large order with price near 1.0 should not exceed 0.99
        result = executor.place_order("TKR", "YES", 10000.0, 0.98, depth_usd=1.0)
        assert result["fill_price"] <= 0.99

    def test_zero_depth_gives_no_fill(self):
        """Zero depth should result in rejected fill."""
        executor = PaperExecutor()
        result = executor.place_order("TKR", "YES", 50.0, 0.50, depth_usd=0.0)
        assert result["status"] == "rejected"
        assert result["fill_size_usd"] == 0.0

    def test_slippage_increases_with_size_relative_to_depth(self):
        """Slippage should scale with size_usd / depth_usd."""
        executor = PaperExecutor()
        price = 0.50
        # 10% of depth
        r10 = executor.place_order("TKR", "YES", 10.0, price, depth_usd=100.0)
        # 50% of depth
        r50 = executor.place_order("TKR", "YES", 50.0, price, depth_usd=100.0)
        assert r50["slippage"] > r10["slippage"]


class TestBankrollFloor:
    def test_min_bankroll_floor_in_params(self):
        """min_bankroll_floor should be in Params with default 100.0."""
        p = Params()
        assert hasattr(p, "min_bankroll_floor")
        assert p.min_bankroll_floor == 100.0

    def test_bankroll_floor_can_be_overridden(self):
        """min_bankroll_floor can be set to a custom value."""
        import dataclasses
        p = dataclasses.replace(Params(), min_bankroll_floor=500.0)
        assert p.min_bankroll_floor == 500.0
