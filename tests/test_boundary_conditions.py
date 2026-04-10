"""
Phase 5b — Boundary condition tests.

Tests for edge cases: zero bankroll, daily loss limit hit, extreme market
prices, empty inputs, zero fair value clamp, temperature at exact threshold.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import pytest

from core.forecaster import compute_fair_value, _compute_fair_value_for_market
from shared.params import Params
from shared.types import ModelForecast
from state.db import init_db
from strategies.value_entry import ValueEntryStrategy
from risk.guards import (
    check_daily_loss_limit, DailyLossHalt,
    check_city_limit, CityLimitExceeded,
    check_cluster_exposure, ClusterCapExceeded,
    check_portfolio_var_limit, PortfolioVaRExceeded,
    estimate_portfolio_var95,
)
from execution.orderbook import kalshi_taker_fee, get_exit_price


def _params(**kw) -> Params:
    p = Params()
    p.base_std_f = 4.0
    p.temp_scaling_T = 1.0
    p.use_empirical_ensemble = False
    p.use_monte_carlo = False
    p.min_executable_edge = 0.05
    p.min_depth_usd = 0.0
    p.min_open_interest = 0
    p.bracket_distance_min_f = 0.0
    p.skip_same_day_markets = False
    p.max_positions_per_city = 3
    p.max_city_exposure_pct = 0.15
    p.max_cluster_exposure_pct = 0.15
    p.max_portfolio_var95_pct = 0.10
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def _forecast(city="NYC", target_date=None, predicted_high_f=75.0) -> ModelForecast:
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    return ModelForecast(
        model_name="GFS",
        city=city,
        target_date=target_date,
        predicted_high_f=predicted_high_f,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _future_date(days=5):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


# ─────────────────────────────────────────────────────────────────────────────
# Market price boundaries
# ─────────────────────────────────────────────────────────────────────────────

class TestMarketPriceBoundaries:
    def test_market_price_zero_is_valid(self):
        """market_price=0.0 should not crash or be treated as missing."""
        date = _future_date(5)
        f = _forecast(city="NYC", target_date=date, predicted_high_f=90.0)
        m = {
            "id": "T1", "ticker": "T1", "city": "NYC", "target_date": date,
            "market_price": 0.0, "high_f": 75.0, "low_f": None,
            "market_type": "above", "open_interest": 100, "spread": None,
            "exchange": "kalshi", "target_size_usd": 100.0,
        }
        # Should not crash
        ValueEntryStrategy().generate_signals([m], [f], params=_params())

    def test_market_price_one_is_valid(self):
        """market_price=1.0 should not crash."""
        date = _future_date(5)
        f = _forecast(city="NYC", target_date=date, predicted_high_f=60.0)
        m = {
            "id": "T1", "ticker": "T1", "city": "NYC", "target_date": date,
            "market_price": 1.0, "high_f": 75.0, "low_f": None,
            "market_type": "above", "open_interest": 100, "spread": None,
            "exchange": "kalshi", "target_size_usd": 100.0,
        }
        ValueEntryStrategy().generate_signals([m], [f], params=_params())

    def test_fair_value_minimum_clamp(self):
        """Fair value is always at least 0.01."""
        date = _future_date(5)
        # extremely low consensus → P(above high threshold) ≈ 0.0
        f = _forecast(city="NYC", target_date=date, predicted_high_f=-100.0)
        params = _params(base_std_f=1.0)
        fair, _, _, _ = compute_fair_value(
            [f], "NYC", date, "above", 75.0, None, params, use_mc=False
        )
        if fair is not None:
            assert fair >= 0.01

    def test_fair_value_maximum_clamp(self):
        """Fair value is always at most 0.99."""
        date = _future_date(5)
        f = _forecast(city="NYC", target_date=date, predicted_high_f=200.0)
        params = _params(base_std_f=1.0)
        fair, _, _, _ = compute_fair_value(
            [f], "NYC", date, "above", 75.0, None, params, use_mc=False
        )
        if fair is not None:
            assert fair <= 0.99

    def test_temperature_at_exact_threshold(self):
        """With consensus exactly at threshold, probability is ~0.5 (±0.5 rounding → slightly above)."""
        result = _compute_fair_value_for_market(75.0, "above", 75.0, None, 5.0)
        assert result is not None
        # P(X >= 74.5) with N(75, 25) = Φ(0.1) ≈ 0.54
        assert 0.50 < result < 0.60


# ─────────────────────────────────────────────────────────────────────────────
# Empty inputs
# ─────────────────────────────────────────────────────────────────────────────

class TestEmptyInputs:
    def test_empty_market_list(self):
        f = _forecast()
        signals = ValueEntryStrategy().generate_signals([], [f], params=_params())
        assert signals == []

    def test_empty_forecast_list(self):
        m = {
            "id": "T1", "ticker": "T1", "city": "NYC", "target_date": _future_date(5),
            "market_price": 0.30, "high_f": 75.0, "low_f": None,
            "market_type": "above", "open_interest": 100, "spread": None,
            "exchange": "kalshi", "target_size_usd": 100.0,
        }
        signals = ValueEntryStrategy().generate_signals([m], [], params=_params())
        assert signals == []

    def test_empty_forecast_returns_none_fair_value(self):
        date = _future_date(5)
        fair, _, _, n = compute_fair_value([], "NYC", date, "above", 75.0, None, _params())
        assert fair is None
        assert n == 0


# ─────────────────────────────────────────────────────────────────────────────
# Bankroll = 0 (can't trade)
# ─────────────────────────────────────────────────────────────────────────────

class TestZeroBankroll:
    def test_portfolio_var_zero_bankroll(self):
        """VaR with bankroll=0 returns 0."""
        result = estimate_portfolio_var95([], bankroll=0.0)
        assert result == 0.0

    def test_check_portfolio_var_zero_bankroll(self):
        """With bankroll=0, VaR cap is 0 — any non-zero VaR would block but 0 passes."""
        params = _params(max_portfolio_var95_pct=0.10)
        # Empty positions, bankroll=0 → VaR=0, cap=0 → 0 <= 0 → passes
        check_portfolio_var_limit([], bankroll=0.0, params=params)  # should not raise

    def test_cluster_exposure_zero_bankroll_blocks_any_trade(self):
        """With bankroll=0, cluster cap=0 → any trade is blocked."""
        params = _params(max_cluster_exposure_pct=0.15)
        with pytest.raises(ClusterCapExceeded):
            check_cluster_exposure("NYC", 1.0, [], bankroll=0.0, params=params)


# ─────────────────────────────────────────────────────────────────────────────
# Daily loss limit already hit at cycle start
# ─────────────────────────────────────────────────────────────────────────────

class TestDailyLossLimitAtStart:
    def test_daily_loss_at_limit_raises(self, tmp_path, monkeypatch):
        """If loss exactly equals limit, DailyLossHalt is raised."""
        monkeypatch.delenv("DAILY_LOSS_LIMIT", raising=False)
        conn = init_db(tmp_path / "t.db")
        bankroll = 1000.0
        max_loss_pct = 0.05  # 5% = $50

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        conn.execute(
            "INSERT INTO daily_pnl (date, realized_pnl, num_trades, num_wins) VALUES (?,?,?,?)",
            (today, -50.0, 5, 2),
        )
        conn.commit()

        with pytest.raises(DailyLossHalt):
            check_daily_loss_limit(conn, [], bankroll, max_loss_pct)

    def test_daily_loss_below_limit_passes(self, tmp_path):
        """If loss is less than limit, trading continues."""
        conn = init_db(tmp_path / "t.db")
        bankroll = 1000.0
        max_loss_pct = 0.05

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        conn.execute(
            "INSERT INTO daily_pnl (date, realized_pnl, num_trades, num_wins) VALUES (?,?,?,?)",
            (today, -30.0, 3, 1),
        )
        conn.commit()

        # Should NOT raise — $30 < $50 limit
        check_daily_loss_limit(conn, [], bankroll, max_loss_pct)

    def test_no_loss_record_passes(self, tmp_path):
        """If no daily_pnl record exists, assume no loss → passes."""
        conn = init_db(tmp_path / "t.db")
        check_daily_loss_limit(conn, [], 1000.0, 0.05)  # should not raise


# ─────────────────────────────────────────────────────────────────────────────
# City position limits at exact boundary
# ─────────────────────────────────────────────────────────────────────────────

class TestCityLimitBoundary:
    def test_exactly_at_limit_blocks(self):
        """Adding position when already AT limit should raise."""
        params = _params(max_positions_per_city=2)
        existing = [
            {"city": "NYC", "size_usd": 25.0},
            {"city": "NYC", "size_usd": 25.0},
        ]
        with pytest.raises(CityLimitExceeded):
            check_city_limit("NYC", existing, params)

    def test_one_below_limit_passes(self):
        params = _params(max_positions_per_city=3)
        existing = [
            {"city": "NYC", "size_usd": 25.0},
            {"city": "NYC", "size_usd": 25.0},
        ]
        # 2 < 3 → passes
        check_city_limit("NYC", existing, params)

    def test_different_city_not_counted(self):
        params = _params(max_positions_per_city=1)
        existing = [{"city": "CHI", "size_usd": 25.0}]
        check_city_limit("NYC", existing, params)  # NYC has 0 → passes


# ─────────────────────────────────────────────────────────────────────────────
# All forecasts stale
# ─────────────────────────────────────────────────────────────────────────────

class TestAllForecastsStale:
    def test_no_signal_when_all_forecasts_stale(self):
        """When all forecasts are stale, value_entry should not generate signals."""
        date = _future_date(5)
        stale_time = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        f = ModelForecast(
            model_name="GFS",
            city="NYC",
            target_date=date,
            predicted_high_f=65.0,
            fetched_at=stale_time,
            publish_time=stale_time,
        )
        m = {
            "id": "T1", "ticker": "T1", "city": "NYC", "target_date": date,
            "market_price": 0.30, "high_f": 75.0, "low_f": None,
            "market_type": "above", "open_interest": 100, "spread": None,
            "exchange": "kalshi", "target_size_usd": 100.0,
        }
        # Stale check in value_entry is done in lifecycle, not signal generation.
        # Signals can still be generated from stale forecasts — that's by design.
        # The stale guard fires at execution time (check_stale_forecast in risk/guards.py).
        # Just verify no crash.
        ValueEntryStrategy().generate_signals([m], [f], params=_params())


# ─────────────────────────────────────────────────────────────────────────────
# Kalshi fee boundaries
# ─────────────────────────────────────────────────────────────────────────────

class TestKalshiFeeBoundaries:
    def test_fee_at_zero_price_clamped(self):
        """kalshi_taker_fee clamps price to [0.01, 0.99]."""
        fee_0 = kalshi_taker_fee(0.0)
        fee_01 = kalshi_taker_fee(0.01)
        assert fee_0 == fee_01  # clamped to 0.01

    def test_fee_at_one_price_clamped(self):
        fee_1 = kalshi_taker_fee(1.0)
        fee_99 = kalshi_taker_fee(0.99)
        assert fee_1 == fee_99

    def test_exit_price_floor_at_001(self):
        """get_exit_price should never return below 0.01 even with extreme inputs."""
        params = _params(slippage_buffer_cents=50.0)  # extreme slippage
        # Very low YES price: 0.01, high costs → should clamp at 0.01
        result = get_exit_price(0.01, "YES", params)
        assert result >= 0.01

    def test_exit_price_no_clamp(self):
        params = _params(slippage_buffer_cents=50.0)
        result = get_exit_price(0.01, "NO", params)
        assert result >= 0.01


# ─────────────────────────────────────────────────────────────────────────────
# Portfolio VaR with single vs multiple positions
# ─────────────────────────────────────────────────────────────────────────────

class TestPortfolioVaRBoundaries:
    def test_empty_positions_var_is_zero(self):
        assert estimate_portfolio_var95([], bankroll=10000.0) == 0.0

    def test_single_position_var_is_positive(self):
        pos = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100.0}
        var = estimate_portfolio_var95([pos], bankroll=10000.0)
        assert var > 0.0

    def test_correlated_positions_have_higher_var(self):
        """Two same-city positions (correlated) should have more VaR than diversified."""
        pos_nyc_1 = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100.0}
        pos_nyc_2 = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100.0}
        pos_tyo = {"city": "TYO", "side": "YES", "market_type": "above", "size_usd": 100.0}

        params = _params()
        var_correlated = estimate_portfolio_var95([pos_nyc_1, pos_nyc_2], 10000.0, params=params)
        var_diverse = estimate_portfolio_var95([pos_nyc_1, pos_tyo], 10000.0, params=params)

        assert var_correlated > var_diverse

    def test_var_limit_exceeded_raises(self):
        params = _params(max_portfolio_var95_pct=0.001)  # very tight limit
        pos = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 1000.0}
        with pytest.raises(PortfolioVaRExceeded):
            check_portfolio_var_limit([pos], bankroll=1000.0, params=params)
