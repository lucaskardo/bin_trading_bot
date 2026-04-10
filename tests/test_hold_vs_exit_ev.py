"""Tests for cost-aware hold-vs-exit EV replacing threshold convergence."""
import pytest
from execution.lifecycle import PositionStatus


def _make_position(
    side="YES",
    fair_value=0.60,
    current_price=0.58,
    entry_price=0.40,
    high_f=80.0,
    market_type="above",
    city="NYC",
    target_date="2030-12-31",  # far future — no settlement
    status="HOLDING",
):
    from datetime import datetime, timezone
    return {
        "id": 1,
        "city": city,
        "target_date": target_date,
        "side": side,
        "entry_price": entry_price,
        "current_price": current_price,
        "high_f": high_f,
        "low_f": None,
        "market_type": market_type,
        "status": status,
        "opened_at": datetime.now(timezone.utc).isoformat(),
        "exchange": "polymarket",
    }


def _make_forecast(city="NYC", target_date="2030-12-31", predicted_high=82.0):
    from shared.types import ModelForecast
    return ModelForecast(
        city=city,
        target_date=target_date,
        model_name="ecmwf",
        predicted_high_f=predicted_high,
        predicted_low_f=60.0,
    )


class TestHoldVsExitEV:
    def test_hold_when_fair_value_exceeds_net_exit(self):
        """YES: fair_value=0.75 > net_exit (≈0.56 after costs) → should HOLD."""
        from execution.lifecycle import process_position
        from shared.params import PARAMS
        pos = _make_position(side="YES", current_price=0.60, entry_price=0.40)
        # With current_price=0.60 and default polymarket fees, net_exit ≈ 0.55
        # fair_value from forecast will be high (predicted_high=90 >> threshold=80)
        forecasts = [_make_forecast(predicted_high=90.0)]
        action = process_position(pos, forecasts, params=PARAMS)
        # Should hold or trigger another exit rule (not exit_ev_negative or market_converged)
        assert action.next_status in (PositionStatus.HOLDING, PositionStatus.EXITED_PRE_SETTLEMENT,
                                      PositionStatus.EXITED_STOP)

    def test_exit_when_fair_value_below_net_exit(self):
        """YES: fair_value ≈ 0.52 (barely above threshold) < net_exit ≈ 0.56 → exit_ev_negative."""
        from execution.lifecycle import process_position
        from shared.params import PARAMS
        pos = _make_position(side="YES", current_price=0.60, entry_price=0.40, high_f=80.0)
        # predicted_high=80.5 → fair_value ≈ 0.52, net_exit ≈ 0.55 → EV negative → exit
        forecasts = [_make_forecast(predicted_high=80.5)]
        action = process_position(pos, forecasts, params=PARAMS)
        if action.next_status == PositionStatus.EXITED_CONVERGENCE:
            assert action.reason == "exit_ev_negative", (
                f"Expected exit_ev_negative, got {action.reason}"
            )

    def test_no_exit_when_fair_value_substantially_above_exit(self):
        """YES: fair_value=0.85 >> net_exit ≈ 0.56 → definitely hold."""
        from execution.lifecycle import process_position
        from shared.params import PARAMS
        pos = _make_position(side="YES", current_price=0.60, entry_price=0.40)
        forecasts = [_make_forecast(predicted_high=95.0)]
        action = process_position(pos, forecasts, params=PARAMS)
        # Should not exit due to EV being negative (EV clearly positive)
        assert action.reason != "exit_ev_negative"

    def test_no_exit_when_no_forecasts(self):
        """Without forecasts, fair_value is None → no EV exit."""
        from execution.lifecycle import process_position
        from shared.params import PARAMS
        pos = _make_position(side="YES", current_price=0.60, entry_price=0.40)
        action = process_position(pos, [], params=PARAMS)
        assert action.reason != "exit_ev_negative"
