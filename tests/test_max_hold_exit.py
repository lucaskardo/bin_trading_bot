"""
Phase 1 — Max-hold-time exit tests.

Verifies that positions held longer than max_hold_hours get EXITED_STOP,
and that the paper override sets a short enough value to recycle capacity.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import pytest

from execution.lifecycle import run_lifecycle_cycle, PositionStatus
from shared.params import Params
from shared.types import ModelForecast


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _params(**kw) -> Params:
    p = Params()
    p.base_std_f = 4.0
    p.temp_scaling_T = 1.0
    p.use_empirical_ensemble = False
    p.use_monte_carlo = False
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def _future_date(days=5):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _holding_position(hours_held=10.0, target_days=5, entry_price=0.40) -> dict:
    opened_at = (datetime.now(timezone.utc) - timedelta(hours=hours_held)).isoformat()
    return {
        "id": 1,
        "ticker": "KXHIGH-NYC-75",
        "city": "NYC",
        "target_date": _future_date(days=target_days),
        "market_type": "above",
        "side": "YES",
        "entry_price": entry_price,
        "current_price": entry_price,
        "size_usd": 50.0,
        "status": "HOLDING",
        "high_f": 75.0,
        "low_f": None,
        "exchange": "kalshi",
        "opened_at": opened_at,
    }


def _forecast(target_days=5, predicted_high_f=80.0) -> ModelForecast:
    return ModelForecast(
        model_name="GFS",
        city="NYC",
        target_date=_future_date(days=target_days),
        predicted_high_f=predicted_high_f,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestMaxHoldTimeParam:
    def test_params_has_max_hold_hours(self):
        """Params must have a max_hold_hours attribute."""
        p = Params()
        assert hasattr(p, "max_hold_hours"), "Params missing max_hold_hours"

    def test_default_max_hold_hours_at_least_24(self):
        """Default max_hold_hours should be >= 24 for live mode."""
        p = Params()
        assert p.max_hold_hours >= 24.0, (
            f"Default max_hold_hours={p.max_hold_hours} is too short for live mode"
        )

    def test_paper_overrides_max_hold_hours_at_most_120(self):
        """PAPER_PARAMS_OVERRIDES must set max_hold_hours to allow positions to reach settlement."""
        from main import PAPER_PARAMS_OVERRIDES
        val = PAPER_PARAMS_OVERRIDES.get("max_hold_hours")
        assert val is not None, "PAPER_PARAMS_OVERRIDES missing max_hold_hours"
        assert val <= 120.0, (
            f"Paper max_hold_hours={val} is too long (cap at 120h)"
        )
        assert val >= 24.0, (
            f"Paper max_hold_hours={val} is too short — positions can't reach settlement"
        )


class TestMaxHoldTimeExit:
    def test_position_held_too_long_exits(self):
        """HOLDING position held 10h past its settlement date with max_hold_hours=8 → EXITED_STOP.

        max_hold_time is a post-settlement cleanup rule: it only fires once the
        target_date has passed and the position was not settled normally.
        """
        # Use yesterday as target_date so settlement has passed
        pos = _holding_position(hours_held=10.0, target_days=-3)
        forecasts = [_forecast(target_days=-3)]  # matching past-date forecast
        params = _params(max_hold_hours=8.0)

        actions = run_lifecycle_cycle([pos], forecasts, params=params)

        assert len(actions) == 1
        assert actions[0].next_status == PositionStatus.EXITED_STOP
        assert actions[0].reason == "max_hold_time"

    def test_position_held_short_enough_does_not_exit(self):
        """HOLDING position held 2h with max_hold_hours=8 → stays HOLDING."""
        pos = _holding_position(hours_held=2.0)
        forecasts = [_forecast()]
        params = _params(max_hold_hours=8.0)

        actions = run_lifecycle_cycle([pos], forecasts, params=params)

        assert len(actions) == 1
        assert actions[0].next_status == PositionStatus.HOLDING, (
            f"Expected HOLDING but got {actions[0].next_status} (reason: {actions[0].reason})"
        )

    def test_opened_position_not_affected_by_max_hold(self):
        """OPENED positions are not touched by max-hold rule (they go to HOLDING first)."""
        pos = _holding_position(hours_held=100.0)
        pos["status"] = "OPENED"  # override to OPENED
        forecasts = [_forecast()]
        params = _params(max_hold_hours=8.0)

        actions = run_lifecycle_cycle([pos], forecasts, params=params)

        assert len(actions) == 1
        # OPENED should transition to HOLDING, not EXITED_STOP
        assert actions[0].next_status == PositionStatus.HOLDING, (
            f"OPENED position should go to HOLDING, not {actions[0].next_status}"
        )
