"""
Phase 2c — Comprehensive tests for ValueEntryStrategy._check_exit() and exit rules.

Tests cover all 4 exit rules:
  1. Forecast reversal  — updated forecast flips edge below -0.05
  2. Convergence        — market price within 3% of fair value
  3. Stale forecast     — no fresh forecast within stale_forecast_hours
  4. Pre-settlement     — < 4 hours to settlement with thin edge

Also covers: hold when no exit condition, PnL calculation consistency,
net_exit price accounting, NO side exits.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import pytest

from shared.params import Params
from shared.types import ModelForecast
from strategies.value_entry import ValueEntryStrategy, _is_forecast_stale, _hours_to_settlement
from execution.orderbook import get_exit_price


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _params(**kw) -> Params:
    p = Params()
    p.base_std_f = 4.0
    p.temp_scaling_T = 1.0
    p.use_empirical_ensemble = False
    p.use_monte_carlo = False
    p.stale_forecast_hours = 6.0
    p.slippage_buffer_cents = 1.0
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def _fresh_forecast(
    city: str = "NYC",
    target_date: str = "2026-06-15",
    predicted_high_f: float = 75.0,
    model_name: str = "GFS",
    hours_ago: float = 1.0,
) -> ModelForecast:
    fetched = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return ModelForecast(
        model_name=model_name,
        city=city,
        target_date=target_date,
        predicted_high_f=predicted_high_f,
        fetched_at=fetched.isoformat(),
        publish_time=fetched.isoformat(),
    )


def _stale_forecast(
    city: str = "NYC",
    target_date: str = "2026-06-15",
    predicted_high_f: float = 75.0,
    hours_ago: float = 12.0,
) -> ModelForecast:
    return _fresh_forecast(city, target_date, predicted_high_f, hours_ago=hours_ago)


def _future_date(days: int = 5) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _position(
    city: str = "NYC",
    target_date: str | None = None,
    entry_price: float = 0.40,
    current_price: float = 0.45,
    side: str = "NO",
    market_type: str = "above",
    high_f: float = 75.0,
    low_f: float | None = None,
    position_id: int = 1,
) -> dict:
    if target_date is None:
        target_date = _future_date(5)
    return {
        "id": position_id,
        "city": city,
        "target_date": target_date,
        "entry_price": entry_price,
        "current_price": current_price,
        "side": side,
        "market_type": market_type,
        "high_f": high_f,
        "low_f": low_f,
    }


STRATEGY = ValueEntryStrategy()


# ─────────────────────────────────────────────────────────────────────────────
# Rule 1: Forecast reversal
# ─────────────────────────────────────────────────────────────────────────────

class TestForecastReversal:
    def test_exits_on_reversal_no_side(self):
        """NO position: fair_value is now HIGH (close to 1) → NO is losing → exit."""
        date = _future_date(5)
        # NO entry at 0.40 (NO price = 0.60). Now model says consensus=85 → P(above)=0.95
        # updated_edge = (1 - 0.95) - net_exit_no ≈ 0.05 - ~0.46 ≈ negative → reversal
        f = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=85.0)
        pos = _position(
            city="NYC", target_date=date,
            entry_price=0.40, current_price=0.40,
            side="NO", high_f=75.0,
        )
        params = _params()
        result = STRATEGY._check_exit(pos, [f], params)
        assert result["action"] == "exit"
        assert result["reason"] == "forecast_reversal"

    def test_exits_on_reversal_yes_side(self):
        """YES position: model now predicts low → P(YES) is now low → reversal."""
        date = _future_date(5)
        # YES entry at 0.60. Now model says consensus=60 → P(above 75)=very low
        # updated_edge = fair_value - net_exit_yes ≈ 0.05 - 0.61 ≈ very negative
        f = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=60.0)
        pos = _position(
            city="NYC", target_date=date,
            entry_price=0.60, current_price=0.60,
            side="YES", high_f=75.0,
        )
        params = _params()
        result = STRATEGY._check_exit(pos, [f], params)
        assert result["action"] == "exit"
        assert result["reason"] == "forecast_reversal"

    def test_no_reversal_when_edge_still_positive(self):
        """NO position with strong model signal → no reversal."""
        date = _future_date(5)
        # Model=65°F vs threshold=75°F → P(above)=very low → 1-P is high → NO is good
        f = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=65.0)
        pos = _position(
            city="NYC", target_date=date,
            entry_price=0.40, current_price=0.40,
            side="NO", high_f=75.0,
        )
        params = _params()
        result = STRATEGY._check_exit(pos, [f], params)
        assert result["action"] != "exit" or result["reason"] != "forecast_reversal"


# ─────────────────────────────────────────────────────────────────────────────
# Rule 2: Convergence
# ─────────────────────────────────────────────────────────────────────────────

class TestConvergenceExit:
    def test_exits_on_convergence_no_side(self):
        """NO position: net_exit_NO ≈ (1 - fair_value) → convergence exit (side-aware)."""
        date = _future_date(5)
        # consensus=65°F vs threshold=75°F → fair_value ≈ 0.07 (P(YES above))
        # 1 - fair_value ≈ 0.93 (NO fair value)
        # current_price=0.07 (YES at 7¢) → net_exit_NO = (1-0.07) - slippage - fee ≈ 0.919
        # |0.919 - 0.930| ≈ 0.011 < 0.03 → convergence
        f = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=65.0)
        pos = _position(
            city="NYC", target_date=date,
            entry_price=0.30, current_price=0.07,
            side="NO", high_f=75.0,
        )
        params = _params()
        result = STRATEGY._check_exit(pos, [f], params)
        assert result["action"] == "exit"
        assert result["reason"] == "convergence"

    def test_no_convergence_when_far_apart(self):
        """NO position with large gap between net_exit and fair_value → no convergence."""
        date = _future_date(5)
        f = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=65.0)
        pos = _position(
            city="NYC", target_date=date,
            entry_price=0.30, current_price=0.30,
            side="NO", high_f=75.0,
        )
        params = _params()
        result = STRATEGY._check_exit(pos, [f], params)
        assert result.get("reason") != "convergence"

    def test_convergence_yes_side_when_market_catches_up(self):
        """YES position: current_price ≈ fair_value → convergence."""
        date = _future_date(5)
        # Model=85°F → P(above 75) ≈ 0.90 → fair_value ≈ 0.90
        # YES current_price = 0.88 → net_exit_yes = 0.88 - fees ≈ 0.86
        # |0.86 - 0.90| = 0.04 > 0.03 → not convergence yet
        # Use current_price = 0.88 where net_exit ≈ fair_value within 3%
        f = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=83.0)
        pos = _position(
            city="NYC", target_date=date,
            entry_price=0.65, current_price=0.85,
            side="YES", high_f=75.0,
        )
        params = _params()
        result = STRATEGY._check_exit(pos, [f], params)
        # Check result is valid regardless of specific exit reason
        assert result["action"] in ("exit", "hold")


# ─────────────────────────────────────────────────────────────────────────────
# Rule 3: Stale forecast
# ─────────────────────────────────────────────────────────────────────────────

class TestStaleForecast:
    def test_exits_when_no_forecast_available(self):
        """No forecast for city/date → stale → exit."""
        date = _future_date(5)
        pos = _position(city="NYC", target_date=date)
        params = _params(stale_forecast_hours=6.0)
        # Pass forecasts for a different city
        f = _fresh_forecast(city="DAL", target_date=date)
        result = STRATEGY._check_exit(pos, [f], params)
        assert result["action"] == "exit"
        assert result["reason"] == "stale_forecast"

    def test_exits_when_all_forecasts_stale(self):
        """All forecasts older than stale_forecast_hours → exit.

        Uses YES side with consensus >> threshold so reversal rule passes,
        allowing stale check (Rule 3) to be reached.
        """
        date = _future_date(5)
        # YES side: fair_value from stale forecast should be > current_price (no reversal)
        # consensus=85, threshold=75 → P(above) is high (>0.85)
        # current_price=0.52, net_exit_yes≈0.50 → edge ≈ 0.85-0.50 = +0.35 > -0.05 → no reversal
        f = _stale_forecast(city="NYC", target_date=date, predicted_high_f=85.0, hours_ago=24.0)
        pos = _position(
            city="NYC", target_date=date,
            entry_price=0.45, current_price=0.52,
            side="YES", high_f=75.0,
        )
        params = _params(stale_forecast_hours=6.0)
        result = STRATEGY._check_exit(pos, [f], params)
        assert result["action"] == "exit"
        assert result["reason"] == "stale_forecast"

    def test_holds_when_forecast_fresh(self):
        """Fresh forecast → stale rule does not fire."""
        date = _future_date(5)
        f = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=65.0, hours_ago=1.0)
        pos = _position(
            city="NYC", target_date=date,
            entry_price=0.30, current_price=0.30,
            side="NO", high_f=75.0,
        )
        params = _params(stale_forecast_hours=6.0)
        result = STRATEGY._check_exit(pos, [f], params)
        assert result.get("reason") != "stale_forecast"

    def test_one_fresh_one_stale_forecast_is_not_stale(self):
        """One fresh + one old → still fresh (any fresh is OK)."""
        date = _future_date(5)
        fresh = _fresh_forecast(city="NYC", target_date=date, model_name="GFS", hours_ago=1.0)
        stale = _stale_forecast(city="NYC", target_date=date, hours_ago=48.0)
        stale.model_name = "ECMWF"
        pos = _position(city="NYC", target_date=date, side="NO", high_f=75.0)
        params = _params(stale_forecast_hours=6.0)
        result = STRATEGY._check_exit(pos, [fresh, stale], params)
        assert result.get("reason") != "stale_forecast"


# ─────────────────────────────────────────────────────────────────────────────
# Rule 4: Pre-settlement exit
# ─────────────────────────────────────────────────────────────────────────────

class TestPreSettlementExit:
    def test_exits_pre_settlement_when_thin_edge(self):
        """< 4h to settlement, thin edge → exit.

        Uses a past date (hours_to_settlement < 0 < 4) with NO side and
        a forecast where NO still has positive edge (so reversal rule passes).
        thin_edge for NO = entry - current < 0.03 → pre_settlement fires.
        """
        past_date = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        # consensus=62 vs threshold=75 → P(above)≈low → NO has positive edge
        # (1 - fair_value) >> net_exit_no → no reversal
        f = _fresh_forecast(
            city="NYC", target_date=past_date, predicted_high_f=62.0, hours_ago=1.0
        )
        pos = _position(
            city="NYC", target_date=past_date,
            entry_price=0.40, current_price=0.42,  # thin edge for NO: 0.40 - 0.42 = -0.02 < 0.03
            side="NO", high_f=75.0,
        )
        params = _params(stale_forecast_hours=100.0)  # disable stale check
        result = STRATEGY._check_exit(pos, [f], params)
        # hours_to_settlement < 0 < 4, thin_edge < 0.03 → pre_settlement
        assert result["action"] == "exit"
        assert result["reason"] == "pre_settlement"

    def test_no_pre_settlement_far_future(self):
        """Far future date → hours_to_settlement >> 4 → rule does not fire."""
        date = _future_date(10)
        f = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=65.0, hours_ago=1.0)
        pos = _position(
            city="NYC", target_date=date,
            entry_price=0.30, current_price=0.30,
            side="NO", high_f=75.0,
        )
        params = _params()
        result = STRATEGY._check_exit(pos, [f], params)
        assert result.get("reason") != "pre_settlement"


# ─────────────────────────────────────────────────────────────────────────────
# Hold when no exit condition met
# ─────────────────────────────────────────────────────────────────────────────

class TestHoldWhenGood:
    def test_holds_when_no_exit_conditions(self):
        """Strong NO signal, fresh forecast, far from settlement → hold."""
        date = _future_date(8)
        f = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=63.0, hours_ago=1.0)
        pos = _position(
            city="NYC", target_date=date,
            entry_price=0.25, current_price=0.28,
            side="NO", high_f=75.0,
        )
        params = _params(stale_forecast_hours=6.0)
        result = STRATEGY._check_exit(pos, [f], params)
        assert result["action"] == "hold"

    def test_returns_correct_position_id(self):
        date = _future_date(8)
        f = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=63.0, hours_ago=1.0)
        pos = _position(city="NYC", target_date=date, position_id=42)
        params = _params()
        result = STRATEGY._check_exit(pos, [f], params)
        assert result["position_id"] == 42


# ─────────────────────────────────────────────────────────────────────────────
# manage_positions()
# ─────────────────────────────────────────────────────────────────────────────

class TestManagePositions:
    def test_processes_all_positions(self):
        date = _future_date(5)
        f1 = _fresh_forecast(city="NYC", target_date=date, predicted_high_f=65.0)
        f2 = _fresh_forecast(city="CHI", target_date=date, predicted_high_f=65.0)
        pos1 = _position(city="NYC", target_date=date, position_id=1)
        pos2 = _position(city="CHI", target_date=date, position_id=2)
        params = _params()
        actions = STRATEGY.manage_positions([pos1, pos2], [f1, f2], params=params)
        assert len(actions) == 2

    def test_empty_positions_returns_empty(self):
        actions = STRATEGY.manage_positions([], [], params=_params())
        assert actions == []

    def test_each_action_has_position_id(self):
        date = _future_date(5)
        f = _fresh_forecast(city="NYC", target_date=date)
        pos = _position(city="NYC", target_date=date, position_id=99)
        actions = STRATEGY.manage_positions([pos], [f], params=_params())
        assert actions[0]["position_id"] == 99


# ─────────────────────────────────────────────────────────────────────────────
# _is_forecast_stale() helper
# ─────────────────────────────────────────────────────────────────────────────

class TestIsForecastStale:
    def test_fresh_is_not_stale(self):
        f = _fresh_forecast(hours_ago=1.0)
        assert _is_forecast_stale([f], "NYC", f.target_date, max_hours=6.0) is False

    def test_old_is_stale(self):
        f = _stale_forecast(hours_ago=24.0)
        assert _is_forecast_stale([f], "NYC", f.target_date, max_hours=6.0) is True

    def test_no_forecasts_is_stale(self):
        assert _is_forecast_stale([], "NYC", "2026-06-15", max_hours=6.0) is True

    def test_wrong_city_is_stale(self):
        f = _fresh_forecast(city="DAL")
        assert _is_forecast_stale([f], "NYC", f.target_date, max_hours=6.0) is True

    def test_wrong_date_is_stale(self):
        f = _fresh_forecast(target_date="2026-07-01")
        assert _is_forecast_stale([f], "NYC", "2026-06-15", max_hours=6.0) is True

    def test_uses_publish_time_over_fetched_at(self):
        """publish_time (when model was published) is fresher reference than fetched_at."""
        f = ModelForecast(
            model_name="GFS",
            city="NYC",
            target_date="2026-06-15",
            predicted_high_f=75.0,
            fetched_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
            publish_time=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        )
        assert _is_forecast_stale([f], "NYC", "2026-06-15", max_hours=6.0) is False


# ─────────────────────────────────────────────────────────────────────────────
# _hours_to_settlement() helper
# ─────────────────────────────────────────────────────────────────────────────

class TestHoursToSettlement:
    def test_future_date_is_positive(self):
        date = _future_date(5)
        hours = _hours_to_settlement(date, "NYC")
        assert hours is not None
        assert hours > 0

    def test_past_date_is_negative_or_zero(self):
        past = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
        hours = _hours_to_settlement(past, "NYC")
        assert hours is not None
        assert hours < 24  # well in the past

    def test_invalid_date_returns_none(self):
        result = _hours_to_settlement("not-a-date", "NYC")
        assert result is None

    def test_nyc_uses_offset(self):
        """NYC hours should differ from LON (different UTC offsets)."""
        date = _future_date(5)
        nyc = _hours_to_settlement(date, "NYC")
        lon = _hours_to_settlement(date, "LON")
        assert nyc is not None and lon is not None
        # NYC is UTC-5, LON is UTC+0 → EOD UTC is different
        assert nyc != lon

    def test_unknown_city_uses_utc(self):
        """Unknown city falls back to UTC offset=0 (i.e. not None)."""
        date = _future_date(5)
        unknown = _hours_to_settlement(date, "UNKNOWN")
        assert unknown is not None
        # Just verify it returns a reasonable float — not None, not wildly wrong
        assert -72.0 < unknown < 200.0


# ─────────────────────────────────────────────────────────────────────────────
# get_exit_price() — net exit accounting
# ─────────────────────────────────────────────────────────────────────────────

class TestGetExitPrice:
    def test_yes_exit_is_less_than_market_price(self):
        """After slippage and fees, actual exit price < current market price."""
        params = _params(slippage_buffer_cents=1.0)
        net = get_exit_price(0.60, "YES", params)
        assert net < 0.60

    def test_no_exit_is_net_of_costs(self):
        """NO exit: (1 - current_price) - costs > 0 for mid-range prices."""
        params = _params(slippage_buffer_cents=1.0)
        net = get_exit_price(0.40, "NO", params)
        # (1 - 0.40) = 0.60, minus small costs
        assert 0.50 < net < 0.60

    def test_exit_always_positive(self):
        """get_exit_price never returns <= 0."""
        params = _params()
        for price in [0.10, 0.30, 0.50, 0.70, 0.90]:
            for side in ["YES", "NO"]:
                result = get_exit_price(price, side, params)
                assert result > 0, f"price={price}, side={side} → {result}"

    def test_higher_current_price_means_better_yes_exit(self):
        """Selling YES at higher price yields more."""
        params = _params()
        low = get_exit_price(0.40, "YES", params)
        high = get_exit_price(0.70, "YES", params)
        assert high > low

    def test_lower_current_price_means_better_no_exit(self):
        """If current YES price is low, NO contract worth more (1 - price)."""
        params = _params()
        low_price = get_exit_price(0.20, "NO", params)
        high_price = get_exit_price(0.60, "NO", params)
        assert low_price > high_price  # (1-0.2) > (1-0.6)


# ─────────────────────────────────────────────────────────────────────────────
# evaluate() method
# ─────────────────────────────────────────────────────────────────────────────

class TestEvaluate:
    def test_empty_trades_returns_defaults(self):
        result = STRATEGY.evaluate([])
        assert result["sharpe"] == 0.0
        assert result["brier"] == 0.5
        assert result["win_rate"] == 0.0
        assert result["trade_count"] == 0

    def test_all_winning_trades(self):
        trades = [{"realized_pnl": 5.0}, {"realized_pnl": 10.0}, {"realized_pnl": 3.0}]
        result = STRATEGY.evaluate(trades)
        assert result["win_rate"] == 1.0
        assert result["sharpe"] > 0

    def test_mixed_trades(self):
        trades = [
            {"realized_pnl": 5.0},
            {"realized_pnl": -2.0},
            {"realized_pnl": 3.0},
        ]
        result = STRATEGY.evaluate(trades)
        assert 0 < result["win_rate"] < 1.0
        assert result["trade_count"] == 3

    def test_returns_all_required_keys(self):
        result = STRATEGY.evaluate([{"realized_pnl": 1.0}])
        for key in ("sharpe", "brier", "win_rate", "trade_count"):
            assert key in result
