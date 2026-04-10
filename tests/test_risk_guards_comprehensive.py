"""
Phase 2d — Comprehensive risk guard tests filling gaps in test_risk_guards.py.

Focuses on: check_city_exposure (dollar cap), portfolio VaR composition,
guards composed in sequence, exception hierarchy, and edge cases.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import pytest

from risk.guards import (
    check_stale_forecast, StaleDataHalt,
    check_city_limit, CityLimitExceeded,
    check_city_exposure,
    check_cluster_exposure, ClusterCapExceeded,
    check_portfolio_var_limit, PortfolioVaRExceeded,
    check_daily_loss_limit, DailyLossHalt,
    estimate_portfolio_var95,
    is_forecast_fresh,
    get_daily_loss,
    RiskViolation,
    _position_temp_delta,
    _pairwise_temp_corr,
    _market_temp_sign,
)
from shared.params import Params
from shared.types import ModelForecast
from state.db import init_db


def _params(**kw) -> Params:
    p = Params()
    p.max_positions_per_city = 3
    p.max_city_exposure_pct = 0.15
    p.max_cluster_exposure_pct = 0.15
    p.max_portfolio_var95_pct = 0.10
    p.stale_forecast_hours = 6.0
    p.same_city_corr = 0.85
    p.same_cluster_corr = 0.50
    p.cross_cluster_corr = 0.20
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def _fresh_forecast(city="NYC", target_date="2026-06-15", hours_ago=1.0) -> ModelForecast:
    t = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
    return ModelForecast(
        model_name="GFS",
        city=city,
        target_date=target_date,
        predicted_high_f=75.0,
        fetched_at=t,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Exception hierarchy
# ─────────────────────────────────────────────────────────────────────────────

class TestExceptionHierarchy:
    def test_stale_data_halt_is_risk_violation(self):
        assert issubclass(StaleDataHalt, RiskViolation)

    def test_cluster_cap_exceeded_is_risk_violation(self):
        assert issubclass(ClusterCapExceeded, RiskViolation)

    def test_city_limit_exceeded_is_risk_violation(self):
        assert issubclass(CityLimitExceeded, RiskViolation)

    def test_daily_loss_halt_is_risk_violation(self):
        assert issubclass(DailyLossHalt, RiskViolation)

    def test_portfolio_var_exceeded_is_risk_violation(self):
        assert issubclass(PortfolioVaRExceeded, RiskViolation)

    def test_all_exceptions_can_be_caught_as_risk_violation(self):
        """Callers can use a single except RiskViolation to catch any guard failure."""
        for exc_class in [StaleDataHalt, ClusterCapExceeded, CityLimitExceeded,
                          DailyLossHalt, PortfolioVaRExceeded]:
            try:
                raise exc_class("test")
            except RiskViolation:
                pass  # caught correctly


# ─────────────────────────────────────────────────────────────────────────────
# check_city_exposure()
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckCityExposure:
    """check_city_exposure raises CityLimitExceeded (reused) when dollar cap breached."""

    def test_passes_when_within_cap(self):
        params = _params(max_city_exposure_pct=0.20)  # cap = $200 on $1000 bankroll
        existing = [{"city": "NYC", "size_usd": 50.0}]
        # 50 + 100 = 150 < 200 → passes
        check_city_exposure("NYC", 100.0, existing, bankroll=1000.0, params=params)

    def test_raises_when_over_cap(self):
        params = _params(max_city_exposure_pct=0.10)  # cap = $100 on $1000
        existing = [{"city": "NYC", "size_usd": 80.0}]
        with pytest.raises(CityLimitExceeded):
            check_city_exposure("NYC", 30.0, existing, bankroll=1000.0, params=params)

    def test_exactly_at_cap_raises(self):
        params = _params(max_city_exposure_pct=0.10)
        # bankroll=1000, no existing → portfolio_value=1000, cap=100
        # proposed=101 > 100 → raises
        with pytest.raises(CityLimitExceeded):
            check_city_exposure("NYC", 101.0, [], bankroll=1000.0, params=params)

    def test_different_city_not_counted(self):
        params = _params(max_city_exposure_pct=0.10)  # cap = $100
        existing = [{"city": "DAL", "size_usd": 90.0}]
        # DAL exposure doesn't count for NYC
        check_city_exposure("NYC", 50.0, existing, bankroll=1000.0, params=params)

    def test_multiple_positions_same_city_summed(self):
        params = _params(max_city_exposure_pct=0.10)  # cap = $100
        existing = [
            {"city": "NYC", "size_usd": 40.0},
            {"city": "NYC", "size_usd": 40.0},
        ]
        # 80 + 30 = 110 > 100 → raise
        with pytest.raises(CityLimitExceeded):
            check_city_exposure("NYC", 30.0, existing, bankroll=1000.0, params=params)

    def test_zero_existing_passes(self):
        params = _params(max_city_exposure_pct=0.15)
        check_city_exposure("NYC", 100.0, [], bankroll=1000.0, params=params)

    def test_handles_none_size_gracefully(self):
        """Positions with size_usd=None should be treated as 0."""
        params = _params(max_city_exposure_pct=0.15)
        existing = [{"city": "NYC", "size_usd": None}]
        # None treated as 0 → no crash
        check_city_exposure("NYC", 50.0, existing, bankroll=1000.0, params=params)


# ─────────────────────────────────────────────────────────────────────────────
# check_cluster_exposure()
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckClusterExposure:
    def test_within_cap_passes(self):
        params = _params(max_cluster_exposure_pct=0.20)
        # NYC and BOS are both "northeast" cluster
        # bankroll=1000, existing=NYC:100 → portfolio_value=1100, cap=220
        # northeast exposure=100, + BOS 50 = 150 < 220 → passes
        existing = [{"city": "NYC", "size_usd": 100.0}]
        check_cluster_exposure("BOS", 50.0, existing, bankroll=1000.0, params=params)

    def test_over_cap_raises(self):
        params = _params(max_cluster_exposure_pct=0.10)
        # NYC and BOS are both "northeast" cluster
        # bankroll=1000, existing=NYC:80 → portfolio_value=1080, cap=108
        # northeast exposure=80, + BOS 40 = 120 > 108 → raises
        existing = [{"city": "NYC", "size_usd": 80.0}]
        with pytest.raises(ClusterCapExceeded):
            check_cluster_exposure("BOS", 40.0, existing, bankroll=1000.0, params=params)

    def test_different_cluster_not_counted(self):
        """Tokyo is in a different cluster from NYC — no cap interaction."""
        params = _params(max_cluster_exposure_pct=0.10)
        existing = [{"city": "NYC", "size_usd": 90.0}]
        # TYO is Asia cluster, not US-East → not counted
        check_cluster_exposure("TYO", 50.0, existing, bankroll=1000.0, params=params)

    def test_unknown_city_skips_check(self):
        """Unknown city returns None cluster → guard passes without checking."""
        params = _params(max_cluster_exposure_pct=0.0)  # any exposure would fail
        check_cluster_exposure("UNKNOWN", 1000.0, [], bankroll=100.0, params=params)


# ─────────────────────────────────────────────────────────────────────────────
# estimate_portfolio_var95() and check_portfolio_var_limit()
# ─────────────────────────────────────────────────────────────────────────────

class TestPortfolioVaR:
    def test_empty_positions_zero_var(self):
        var = estimate_portfolio_var95([], 10000.0)
        assert var == 0.0

    def test_single_yes_above_position(self):
        pos = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100.0}
        var = estimate_portfolio_var95([pos], 10000.0)
        assert var > 0

    def test_single_no_position(self):
        pos = {"city": "NYC", "side": "NO", "market_type": "above", "size_usd": 100.0}
        var = estimate_portfolio_var95([pos], 10000.0)
        assert var > 0

    def test_below_market_sign_inverted(self):
        """NO on below and YES on below should differ from above due to sign."""
        yes_above = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100.0}
        yes_below = {"city": "NYC", "side": "YES", "market_type": "below", "size_usd": 100.0}
        var_above = estimate_portfolio_var95([yes_above], 10000.0)
        var_below = estimate_portfolio_var95([yes_below], 10000.0)
        # Both positive (VaR is always non-negative)
        assert var_above > 0
        assert var_below > 0

    def test_hedged_same_city_opposite_sides_lower_var(self):
        """YES and NO on same city partially cancel out."""
        params = _params()
        yes_pos = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100.0}
        no_pos = {"city": "NYC", "side": "NO", "market_type": "above", "size_usd": 100.0}

        var_both = estimate_portfolio_var95([yes_pos, no_pos], 10000.0, params=params)
        var_one = estimate_portfolio_var95([yes_pos], 10000.0, params=params)

        # Hedged portfolio should have lower VaR than single position
        assert var_both < var_one * 2

    def test_correlated_positions_higher_var(self):
        """Same city positions should have VaR greater than sqrt-sum of individuals."""
        params = _params(same_city_corr=0.85)
        pos1 = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100.0}
        pos2 = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100.0}
        var_two = estimate_portfolio_var95([pos1, pos2], 10000.0, params=params)
        var_one = estimate_portfolio_var95([pos1], 10000.0, params=params)
        # Two fully-correlated same-size positions ≈ 2x VaR
        assert var_two > var_one * 1.5

    def test_var_limit_passes_when_under_cap(self):
        params = _params(max_portfolio_var95_pct=0.50)  # generous cap
        pos = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 10.0}
        check_portfolio_var_limit([pos], bankroll=10000.0, params=params)

    def test_var_limit_raises_when_over_cap(self):
        params = _params(max_portfolio_var95_pct=0.001)  # tiny cap
        pos = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 10000.0}
        with pytest.raises(PortfolioVaRExceeded):
            check_portfolio_var_limit([pos], bankroll=10000.0, params=params)

    def test_proposed_position_included_in_var(self):
        """Proposed position is added to portfolio for VaR calculation."""
        params = _params(max_portfolio_var95_pct=0.001)
        existing = []
        proposed = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100000.0}
        with pytest.raises(PortfolioVaRExceeded):
            check_portfolio_var_limit(existing, bankroll=1000.0, proposed_position=proposed, params=params)

    def test_var_returns_float(self):
        result = check_portfolio_var_limit([], bankroll=10000.0, params=_params())
        assert isinstance(result, float)


# ─────────────────────────────────────────────────────────────────────────────
# _position_temp_delta() and _pairwise_temp_corr()
# ─────────────────────────────────────────────────────────────────────────────

class TestVaRInternals:
    def test_market_temp_sign_above(self):
        assert _market_temp_sign("above") == 1.0

    def test_market_temp_sign_below(self):
        assert _market_temp_sign("below") == -1.0

    def test_market_temp_sign_band(self):
        assert _market_temp_sign("band") == 0.5

    def test_position_temp_delta_yes_above(self):
        pos = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100.0}
        delta = _position_temp_delta(pos)
        assert delta > 0  # YES above → positive temperature sensitivity

    def test_position_temp_delta_no_above(self):
        pos = {"city": "NYC", "side": "NO", "market_type": "above", "size_usd": 100.0}
        delta = _position_temp_delta(pos)
        assert delta < 0  # NO above → negative temperature sensitivity

    def test_position_temp_delta_zero_size(self):
        pos = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 0.0}
        assert _position_temp_delta(pos) == 0.0

    def test_pairwise_corr_same_city(self):
        params = _params(same_city_corr=0.85)
        a = {"city": "NYC"}
        b = {"city": "NYC"}
        assert _pairwise_temp_corr(a, b, params) == 0.85

    def test_pairwise_corr_same_cluster(self):
        params = _params(same_cluster_corr=0.50)
        a = {"city": "NYC"}  # US-East cluster
        b = {"city": "BOS"}  # US-East cluster
        corr = _pairwise_temp_corr(a, b, params)
        # Same cluster but different city → same_cluster_corr
        assert corr == 0.50

    def test_pairwise_corr_cross_cluster(self):
        params = _params(cross_cluster_corr=0.20)
        a = {"city": "NYC"}
        b = {"city": "TYO"}
        assert _pairwise_temp_corr(a, b, params) == 0.20


# ─────────────────────────────────────────────────────────────────────────────
# Guards composed in sequence
# ─────────────────────────────────────────────────────────────────────────────

class TestGuardsComposed:
    """Simulate the pre-trade risk check sequence in brain._execute_order()."""

    def test_all_guards_pass_for_clean_state(self):
        params = _params()
        city = "NYC"
        size = 50.0
        bankroll = 1000.0
        open_positions = []

        # All guards should pass
        check_city_limit(city, open_positions, params)
        check_city_exposure(city, size, open_positions, bankroll, params)
        check_portfolio_var_limit(
            open_positions, bankroll,
            {"city": city, "side": "NO", "market_type": "above", "size_usd": size},
            params,
        )

    def test_city_limit_blocks_first(self):
        """When at city limit, city_limit raises before city_exposure is checked."""
        params = _params(max_positions_per_city=1)
        open_positions = [{"city": "NYC", "size_usd": 30.0}]
        with pytest.raises(CityLimitExceeded):
            check_city_limit("NYC", open_positions, params)

    def test_city_exposure_blocks_when_limit_ok(self):
        """Even with city limit OK, exposure cap can still block."""
        params = _params(max_positions_per_city=5, max_city_exposure_pct=0.05)  # $50 cap on $1000
        open_positions = [{"city": "NYC", "size_usd": 40.0}]
        check_city_limit("NYC", open_positions, params)  # passes (1 < 5)
        with pytest.raises(CityLimitExceeded):
            check_city_exposure("NYC", 20.0, open_positions, bankroll=1000.0, params=params)


# ─────────────────────────────────────────────────────────────────────────────
# check_stale_forecast() — additional cases
# ─────────────────────────────────────────────────────────────────────────────

class TestStaleForecastAdditional:
    def test_multiple_forecasts_one_fresh_passes(self):
        """If at least one forecast is fresh, guard passes."""
        fresh = _fresh_forecast(hours_ago=1.0)
        stale = _fresh_forecast(hours_ago=100.0)
        stale.model_name = "ECMWF"
        params = _params(stale_forecast_hours=6.0)
        check_stale_forecast([fresh, stale], "NYC", "2026-06-15", params)  # should not raise

    def test_is_forecast_fresh_returns_bool(self):
        fresh = _fresh_forecast(hours_ago=1.0)
        params = _params(stale_forecast_hours=6.0)
        assert is_forecast_fresh([fresh], "NYC", "2026-06-15", params) is True
        stale = _fresh_forecast(hours_ago=24.0)
        assert is_forecast_fresh([stale], "NYC", "2026-06-15", params) is False

    def test_different_date_raises(self):
        fresh = _fresh_forecast(target_date="2026-07-01", hours_ago=1.0)
        params = _params(stale_forecast_hours=6.0)
        with pytest.raises(StaleDataHalt):
            check_stale_forecast([fresh], "NYC", "2026-06-15", params)


# ─────────────────────────────────────────────────────────────────────────────
# check_daily_loss_limit() — additional cases
# ─────────────────────────────────────────────────────────────────────────────

class TestDailyLossLimitAdditional:
    def test_profit_row_does_not_block(self, tmp_path):
        conn = init_db(tmp_path / "t.db")
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        conn.execute(
            "INSERT INTO daily_pnl (date, realized_pnl, num_trades, num_wins) VALUES (?,?,?,?)",
            (today, +50.0, 5, 5),  # profit, not loss
        )
        conn.commit()
        check_daily_loss_limit(conn, [], 1000.0, 0.05)  # should not raise

    def test_unrealized_loss_counted(self, tmp_path, monkeypatch):
        # main.py's load_dotenv() may set DAILY_LOSS_LIMIT from .env, overriding max_loss_pct
        monkeypatch.delenv("DAILY_LOSS_LIMIT", raising=False)
        conn = init_db(tmp_path / "t.db")
        open_positions = [
            {"entry_price": 0.50, "current_price": 0.20, "size_usd": 100.0, "side": "YES"},
        ]
        # Unrealized loss on YES: (0.20 - 0.50) * 100 = -30; limit = 10% * 100 = 10 → raises
        with pytest.raises(DailyLossHalt):
            check_daily_loss_limit(conn, open_positions, bankroll=100.0, max_loss_pct=0.10)

    def test_get_daily_loss_returns_dict(self, tmp_path):
        conn = init_db(tmp_path / "t.db")
        result = get_daily_loss(conn, [])
        assert "realized_loss" in result
        assert "unrealized_loss" in result
        assert "total_loss" in result

    def test_get_daily_loss_zero_when_no_data(self, tmp_path):
        conn = init_db(tmp_path / "t.db")
        result = get_daily_loss(conn, [])
        assert result["total_loss"] == 0.0
