from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from risk.guards import forecast_coverage_status


def _mf(*, city="SEA", target_date="2026-04-07", age_minutes: int):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=age_minutes)).isoformat()
    return SimpleNamespace(
        city=city,
        target_date=target_date,
        publish_time=ts,
        fetched_at=ts,
    )


def test_22_minute_publish_is_fresh_for_900s_loop(monkeypatch):
    monkeypatch.setenv("POLL_INTERVAL_S", "900")
    forecasts = [_mf(age_minutes=22)]
    status = forecast_coverage_status(forecasts, "SEA", "2026-04-07", max_hours=0.25)
    assert status == "fresh", f"expected fresh under cadence floor, got {status}"


def test_truly_old_forecast_remains_stale(monkeypatch):
    monkeypatch.setenv("POLL_INTERVAL_S", "900")
    forecasts = [_mf(age_minutes=240)]
    status = forecast_coverage_status(forecasts, "SEA", "2026-04-07", max_hours=0.25)
    assert status == "stale", f"expected stale for 4h-old publish, got {status}"


def test_missing_forecasts_remains_missing(monkeypatch):
    monkeypatch.setenv("POLL_INTERVAL_S", "900")
    status = forecast_coverage_status([], "SEA", "2026-04-07", max_hours=0.25)
    assert status == "missing"
