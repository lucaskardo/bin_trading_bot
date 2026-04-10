"""
Phase 3d — Comprehensive tests for execution/orderbook.py.

Tests cover: VWAP calculation, depth estimation, empty orderbook handling,
Kalshi fee formula, Polymarket fee formula, spread, get_executable_price,
get_exit_price, liquidity check.
"""

from __future__ import annotations

import pytest

from execution.orderbook import (
    OrderbookLevel,
    ExecutionInfo,
    _compute_vwap,
    _estimate_depth,
    get_executable_price,
    get_exit_price,
    kalshi_taker_fee,
    kalshi_maker_fee,
    kalshi_fee_rate,
    polymarket_fee,
)
from shared.params import Params


def _params(**kw) -> Params:
    p = Params()
    p.slippage_buffer_cents = 1.0   # 1¢
    p.min_depth_usd = 50.0
    for k, v in kw.items():
        setattr(p, k, v)
    return p


# ─────────────────────────────────────────────────────────────────────────────
# _compute_vwap()
# ─────────────────────────────────────────────────────────────────────────────

class TestComputeVWAP:
    def test_single_level_full_fill(self):
        levels = [OrderbookLevel(price=0.50, size_usd=100.0)]
        vwap, depth = _compute_vwap(levels, target_size_usd=50.0)
        assert vwap == pytest.approx(0.50)
        assert depth == pytest.approx(100.0)

    def test_two_levels_partial_fill(self):
        # target=75, first level=50@0.40, second=50@0.60
        # fills: 50@0.40 + 25@0.60 = 20 + 15 = 35 total cost; vwap = 35/75 = 0.4667
        levels = [
            OrderbookLevel(price=0.40, size_usd=50.0),
            OrderbookLevel(price=0.60, size_usd=50.0),
        ]
        vwap, depth = _compute_vwap(levels, target_size_usd=75.0)
        assert vwap == pytest.approx(35.0 / 75.0, abs=1e-6)
        assert depth == pytest.approx(100.0)

    def test_single_level_price_returned_when_empty(self):
        levels = [OrderbookLevel(price=0.45, size_usd=0.0)]
        vwap, depth = _compute_vwap(levels, target_size_usd=100.0)
        assert vwap == pytest.approx(0.45)

    def test_empty_levels_returns_half(self):
        vwap, depth = _compute_vwap([], target_size_usd=100.0)
        assert vwap == pytest.approx(0.5)
        assert depth == pytest.approx(0.0)

    def test_total_depth_is_sum_of_all_levels(self):
        levels = [
            OrderbookLevel(price=0.30, size_usd=40.0),
            OrderbookLevel(price=0.35, size_usd=60.0),
            OrderbookLevel(price=0.40, size_usd=80.0),
        ]
        _, depth = _compute_vwap(levels, target_size_usd=50.0)
        assert depth == pytest.approx(180.0)

    def test_vwap_equals_price_for_uniform_book(self):
        """When all levels have same price, VWAP = that price."""
        levels = [OrderbookLevel(price=0.45, size_usd=50.0)] * 4
        vwap, _ = _compute_vwap(levels, target_size_usd=100.0)
        assert vwap == pytest.approx(0.45)

    def test_large_target_takes_whole_book(self):
        """Requesting more than available → fills whole book."""
        levels = [
            OrderbookLevel(price=0.30, size_usd=30.0),
            OrderbookLevel(price=0.35, size_usd=30.0),
        ]
        # total available = 60; request 1000 → fills all 60
        # VWAP = (30*0.30 + 30*0.35) / 60 = (9 + 10.5) / 60 = 19.5/60 = 0.325
        vwap, depth = _compute_vwap(levels, target_size_usd=1000.0)
        assert vwap == pytest.approx(0.325, abs=1e-6)
        assert depth == pytest.approx(60.0)


# ─────────────────────────────────────────────────────────────────────────────
# _estimate_depth()
# ─────────────────────────────────────────────────────────────────────────────

class TestEstimateDepth:
    def test_midpoint_has_most_depth(self):
        """Contracts near 50¢ are most liquid."""
        d_50 = _estimate_depth(0.50, 100.0)
        d_10 = _estimate_depth(0.10, 100.0)
        d_90 = _estimate_depth(0.90, 100.0)
        assert d_50 > d_10
        assert d_50 > d_90

    def test_extreme_prices_have_less_depth(self):
        d_extreme = _estimate_depth(0.02, 100.0)
        d_mid = _estimate_depth(0.50, 100.0)
        assert d_mid > d_extreme

    def test_depth_always_positive(self):
        for price in [0.01, 0.10, 0.30, 0.50, 0.70, 0.90, 0.99]:
            depth = _estimate_depth(price, 100.0)
            assert depth > 0, f"price={price} → depth={depth}"

    def test_minimum_depth_is_10(self):
        """Returns at least $10 even for extreme prices."""
        d = _estimate_depth(0.01, 100.0)
        assert d >= 10.0


# ─────────────────────────────────────────────────────────────────────────────
# get_executable_price()
# ─────────────────────────────────────────────────────────────────────────────

class TestGetExecutablePrice:
    def test_returns_execution_info(self):
        result = get_executable_price("T1", "YES", 100.0, 0.50, params=_params())
        assert isinstance(result, ExecutionInfo)

    def test_without_orderbook_uses_fallback(self):
        result = get_executable_price("T1", "YES", 100.0, 0.50, orderbook=None, params=_params())
        # executable_price = fallback + slippage + fees > fallback
        assert result.executable_price > 0.50

    def test_with_orderbook_uses_vwap(self):
        levels = [OrderbookLevel(price=0.45, size_usd=200.0)]
        result = get_executable_price("T1", "YES", 100.0, 0.50, orderbook=levels, params=_params())
        # Should use VWAP from orderbook (0.45), not fallback (0.50)
        assert result.vwap_price == pytest.approx(0.45)

    def test_executable_price_includes_slippage_and_fees(self):
        params = _params(slippage_buffer_cents=2.0)  # 2¢ slippage
        result = get_executable_price("T1", "YES", 100.0, 0.50, params=params, exchange="kalshi")
        slippage = 0.02
        expected_raw = 0.50 + slippage
        fee = kalshi_taker_fee(expected_raw)
        expected = expected_raw + fee
        assert result.executable_price == pytest.approx(min(0.99, expected), abs=1e-4)

    def test_liquidity_check_passes_with_sufficient_depth(self):
        levels = [OrderbookLevel(price=0.50, size_usd=200.0)]
        params = _params(min_depth_usd=50.0)
        result = get_executable_price("T1", "YES", 100.0, 0.50, orderbook=levels, params=params)
        assert result.is_liquid is True

    def test_liquidity_check_fails_with_thin_depth(self):
        levels = [OrderbookLevel(price=0.50, size_usd=10.0)]
        params = _params(min_depth_usd=100.0)
        result = get_executable_price("T1", "YES", 100.0, 0.50, orderbook=levels, params=params)
        assert result.is_liquid is False

    def test_executable_price_clamped_to_valid_range(self):
        # Even with extreme params, price should stay in (0, 1)
        params = _params(slippage_buffer_cents=50.0)
        result = get_executable_price("T1", "YES", 100.0, 0.95, params=params)
        assert 0.01 <= result.executable_price <= 0.99

    def test_depth_usd_returned(self):
        levels = [
            OrderbookLevel(price=0.40, size_usd=80.0),
            OrderbookLevel(price=0.45, size_usd=60.0),
        ]
        result = get_executable_price("T1", "NO", 100.0, 0.40, orderbook=levels, params=_params())
        assert result.depth_usd == pytest.approx(140.0)

    def test_slippage_est_is_non_negative(self):
        result = get_executable_price("T1", "YES", 100.0, 0.50, params=_params())
        assert result.slippage_est >= 0


# ─────────────────────────────────────────────────────────────────────────────
# get_exit_price()
# ─────────────────────────────────────────────────────────────────────────────

class TestGetExitPrice:
    def test_yes_exit_deducts_slippage_and_fee(self):
        params = _params(slippage_buffer_cents=1.0)
        price = 0.60
        net = get_exit_price(price, "YES", params, exchange="kalshi")
        expected = price - (1.0 / 100.0) - kalshi_taker_fee(price)
        assert net == pytest.approx(expected, abs=1e-6)

    def test_no_exit_is_complement_minus_costs(self):
        params = _params(slippage_buffer_cents=1.0)
        price = 0.40
        net = get_exit_price(price, "NO", params, exchange="kalshi")
        expected = (1.0 - price) - (1.0 / 100.0) - kalshi_taker_fee(price)
        assert net == pytest.approx(expected, abs=1e-6)

    def test_exit_never_negative(self):
        params = _params(slippage_buffer_cents=1.0)
        for p in [0.10, 0.30, 0.50, 0.70, 0.90]:
            for side in ["YES", "NO"]:
                result = get_exit_price(p, side, params)
                assert result > 0, f"p={p}, side={side} → {result}"

    def test_yes_exit_increases_with_price(self):
        params = _params()
        low = get_exit_price(0.40, "YES", params)
        high = get_exit_price(0.70, "YES", params)
        assert high > low

    def test_no_exit_decreases_with_yes_price(self):
        """Higher YES price = lower NO value."""
        params = _params()
        low_yes = get_exit_price(0.20, "NO", params)
        high_yes = get_exit_price(0.60, "NO", params)
        assert low_yes > high_yes


# ─────────────────────────────────────────────────────────────────────────────
# Fee formulas
# ─────────────────────────────────────────────────────────────────────────────

class TestKalshiTakerFee:
    def test_formula_at_50c(self):
        assert kalshi_taker_fee(0.50) == pytest.approx(0.0175, abs=1e-9)

    def test_formula_at_10c(self):
        assert kalshi_taker_fee(0.10) == pytest.approx(0.0063, abs=1e-9)

    def test_formula_at_5c(self):
        # 0.07 * 0.05 * 0.95 = 0.003325
        assert kalshi_taker_fee(0.05) == pytest.approx(0.003325, abs=1e-9)

    def test_is_symmetric_around_50c(self):
        for p in [0.10, 0.20, 0.30, 0.40]:
            assert kalshi_taker_fee(p) == pytest.approx(kalshi_taker_fee(1 - p), abs=1e-9)

    def test_peaks_at_50c(self):
        fee_50 = kalshi_taker_fee(0.50)
        for p in [0.1, 0.2, 0.3, 0.7, 0.8, 0.9]:
            assert kalshi_taker_fee(p) < fee_50

    def test_never_negative(self):
        for p in [0.01, 0.25, 0.50, 0.75, 0.99]:
            assert kalshi_taker_fee(p) >= 0

    def test_kalshi_fee_rate_alias(self):
        for p in [0.10, 0.50, 0.90]:
            assert kalshi_fee_rate(p) == kalshi_taker_fee(p)


class TestKalshiMakerFee:
    def test_is_quarter_taker(self):
        for p in [0.1, 0.3, 0.5, 0.7, 0.9]:
            assert kalshi_maker_fee(p) == pytest.approx(kalshi_taker_fee(p) * 0.25, abs=1e-9)


class TestPolymarketFee:
    def test_yes_side_formula(self):
        """YES fee: 0.02 * (1 - price)."""
        for p in [0.30, 0.50, 0.70]:
            assert polymarket_fee(p, "YES") == pytest.approx(0.02 * (1 - p), abs=1e-9)

    def test_no_side_formula(self):
        """NO fee: 0.02 * price."""
        for p in [0.30, 0.50, 0.70]:
            assert polymarket_fee(p, "NO") == pytest.approx(0.02 * p, abs=1e-9)

    def test_yes_is_default(self):
        assert polymarket_fee(0.60) == polymarket_fee(0.60, "YES")

    def test_fees_never_negative(self):
        for p in [0.01, 0.25, 0.50, 0.75, 0.99]:
            assert polymarket_fee(p, "YES") >= 0
            assert polymarket_fee(p, "NO") >= 0


# ─────────────────────────────────────────────────────────────────────────────
# OrderbookLevel dataclass
# ─────────────────────────────────────────────────────────────────────────────

class TestOrderbookLevel:
    def test_creation(self):
        lv = OrderbookLevel(price=0.45, size_usd=100.0)
        assert lv.price == 0.45
        assert lv.size_usd == 100.0

    def test_multi_level_book_sorted(self):
        """Ascending price order fills at best prices first."""
        levels = [
            OrderbookLevel(price=0.30, size_usd=50.0),
            OrderbookLevel(price=0.35, size_usd=50.0),
            OrderbookLevel(price=0.40, size_usd=50.0),
        ]
        vwap, _ = _compute_vwap(levels, 75.0)
        # fills 50@0.30 + 25@0.35 = 15+8.75=23.75/75 = 0.3167
        assert vwap == pytest.approx((50 * 0.30 + 25 * 0.35) / 75.0, abs=1e-5)
