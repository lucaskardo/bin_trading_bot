"""Tests: canonical function consolidation (Phase 4).

Verifies that is_forecast_stale and hours_to_settlement in risk.guards
work correctly, and that value_entry.py and lifecycle.py delegate to them.
"""
import pytest
from datetime import datetime, timezone, timedelta
from shared.types import ModelForecast


def _make_forecast(city="NYC", target_date="2026-06-01",
                   fetched_at=None, publish_time=None, model_name="GFS",
                   predicted_high_f=75.0):
    fa = fetched_at or datetime.now(timezone.utc).isoformat()
    return ModelForecast(
        city=city, target_date=target_date, model_name=model_name,
        predicted_high_f=predicted_high_f, run_id="run1",
        source_url="test://", fetched_at=fa, publish_time=publish_time,
    )


class TestIsForcastStale:
    def test_fresh_forecast_not_stale(self):
        from risk.guards import is_forecast_stale
        fc = _make_forecast(fetched_at=datetime.now(timezone.utc).isoformat())
        assert is_forecast_stale([fc], "NYC", "2026-06-01", max_hours=24) is False

    def test_old_forecast_is_stale(self):
        from risk.guards import is_forecast_stale
        old_time = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        fc = _make_forecast(fetched_at=old_time)
        assert is_forecast_stale([fc], "NYC", "2026-06-01", max_hours=24) is True

    def test_no_forecasts_is_stale(self):
        from risk.guards import is_forecast_stale
        assert is_forecast_stale([], "NYC", "2026-06-01", max_hours=24) is True

    def test_publish_time_takes_precedence(self):
        from risk.guards import is_forecast_stale
        # Fetched recently but publish_time is old
        old_publish = (datetime.now(timezone.utc) - timedelta(hours=50)).isoformat()
        fc = _make_forecast(
            fetched_at=datetime.now(timezone.utc).isoformat(),
            publish_time=old_publish,
        )
        # Should be stale because publish_time is 50h old (> 24h max)
        assert is_forecast_stale([fc], "NYC", "2026-06-01", max_hours=24) is True

    def test_value_entry_delegates_to_canonical(self):
        from strategies.value_entry import _is_forecast_stale
        from risk.guards import is_forecast_stale
        fc = _make_forecast(fetched_at=datetime.now(timezone.utc).isoformat())
        # Both should return the same result
        canonical = is_forecast_stale([fc], "NYC", "2026-06-01", max_hours=24)
        local = _is_forecast_stale([fc], "NYC", "2026-06-01", max_hours=24)
        assert canonical == local

    def test_lifecycle_delegates_to_canonical(self):
        from execution.lifecycle import _is_forecast_stale
        from risk.guards import is_forecast_stale
        fc = _make_forecast(fetched_at=datetime.now(timezone.utc).isoformat())
        canonical = is_forecast_stale([fc], "NYC", "2026-06-01", max_hours=24)
        local = _is_forecast_stale([fc], "NYC", "2026-06-01", max_hours=24)
        assert canonical == local


class TestHoursToSettlement:
    def test_returns_float_for_known_city(self):
        from risk.guards import hours_to_settlement
        # Use tomorrow to ensure positive hours
        from datetime import date, timedelta
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        h = hours_to_settlement(tomorrow, "NYC")
        assert h is not None
        assert isinstance(h, float)

    def test_returns_float_for_unknown_city(self):
        from risk.guards import hours_to_settlement
        from datetime import date, timedelta
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        h = hours_to_settlement(tomorrow, "UNKNOWN")
        assert h is not None

    def test_value_entry_and_lifecycle_agree(self):
        from strategies.value_entry import _hours_to_settlement as ve_h
        from execution.lifecycle import _hours_to_settlement as lc_h
        from datetime import date, timedelta
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        h_ve = ve_h(tomorrow, "NYC")
        h_lc = lc_h(tomorrow, "NYC")
        # Both should be very close (same function)
        assert h_ve is not None and h_lc is not None
        assert abs(h_ve - h_lc) < 0.01
