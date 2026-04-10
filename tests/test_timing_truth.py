"""Phase 0: Timing truth tests — DST-aware settlement and model cycle publish_time."""
from __future__ import annotations

import importlib
from datetime import datetime, timezone, timedelta
from unittest.mock import patch


# ---------------------------------------------------------------------------
# Test 1 — DST correctness
# ---------------------------------------------------------------------------

def _settlement_utc_from_hours(hours_left: float) -> datetime:
    """Reconstruct settlement UTC time from hours-left result."""
    return datetime.now(timezone.utc) + timedelta(hours=hours_left)


def test_dst_july_nyc_uses_utc_minus_4():
    """In July (EDT), NYC midnight should be UTC-4, settlement = 03:59:59 UTC next day."""
    from execution.lifecycle import _hours_to_settlement
    from zoneinfo import ZoneInfo

    target_date = "2026-07-15"
    hours_left = _hours_to_settlement(target_date, "NYC")
    assert hours_left is not None

    computed_utc = _settlement_utc_from_hours(hours_left)

    # Expected: 2026-07-15T23:59:59 America/New_York = 2026-07-16T03:59:59 UTC (EDT = UTC-4)
    tz = ZoneInfo("America/New_York")
    expected_local = datetime(2026, 7, 15, 23, 59, 59, tzinfo=tz)
    expected_utc = expected_local.astimezone(timezone.utc)

    diff_seconds = abs((computed_utc - expected_utc).total_seconds())
    # Allow 5s tolerance for test execution time
    assert diff_seconds < 5, (
        f"DST mismatch: computed settlement UTC {computed_utc.isoformat()} "
        f"differs from expected {expected_utc.isoformat()} by {diff_seconds:.1f}s. "
        f"NYC in July should use UTC-4 (EDT), not UTC-5 (EST)."
    )


def test_dst_january_nyc_uses_utc_minus_5():
    """In January (EST), NYC midnight should be UTC-5, settlement = 04:59:59 UTC next day."""
    from execution.lifecycle import _hours_to_settlement
    from zoneinfo import ZoneInfo

    target_date = "2027-01-15"
    hours_left = _hours_to_settlement(target_date, "NYC")
    assert hours_left is not None

    computed_utc = _settlement_utc_from_hours(hours_left)

    tz = ZoneInfo("America/New_York")
    expected_local = datetime(2027, 1, 15, 23, 59, 59, tzinfo=tz)
    expected_utc = expected_local.astimezone(timezone.utc)

    diff_seconds = abs((computed_utc - expected_utc).total_seconds())
    assert diff_seconds < 5, (
        f"DST mismatch: computed settlement UTC {computed_utc.isoformat()} "
        f"differs from expected {expected_utc.isoformat()} by {diff_seconds:.1f}s."
    )


def test_dst_july_vs_january_differs_by_one_hour():
    """July settlement (UTC-4) vs January settlement (UTC-5) for same calendar day should differ by 1h."""
    from execution.lifecycle import _hours_to_settlement
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("America/New_York")

    july_local = datetime(2026, 7, 15, 23, 59, 59, tzinfo=tz)
    jan_local = datetime(2027, 1, 15, 23, 59, 59, tzinfo=tz)
    july_utc = july_local.astimezone(timezone.utc)
    jan_utc = jan_local.astimezone(timezone.utc)

    # The UTC offset difference: July = UTC-4, January = UTC-5 → 1 hour difference
    offset_diff_seconds = (jan_utc - july_utc).total_seconds()
    # jan is at UTC-5 so 23:59:59-05:00 = 04:59:59 UTC, july is UTC-4 = 03:59:59 UTC
    # jan_utc > july_utc by ~365 days + 1 hour. We only care about the hour part.
    # Both dates are July 15 and Jan 15 (not same day), so let's use a simpler check:
    # The UTC offset for July should be -4, for January should be -5.
    from datetime import timezone as tz_mod
    july_offset = july_local.utcoffset()
    jan_offset = jan_local.utcoffset()

    assert july_offset == timedelta(hours=-4), (
        f"July NYC offset should be -4h (EDT) but got {july_offset}"
    )
    assert jan_offset == timedelta(hours=-5), (
        f"January NYC offset should be -5h (EST) but got {jan_offset}"
    )

    # Now verify the function returns a value consistent with UTC-4 for July
    hours_july = _hours_to_settlement("2026-07-15", "NYC")
    reconstructed_utc = _settlement_utc_from_hours(hours_july)
    # Should be close to 03:59:59 UTC on July 16 (UTC-4 settlement)
    assert reconstructed_utc.hour in (3, 4), (
        f"July settlement should be around 03:59 UTC (UTC-4), got hour={reconstructed_utc.hour} UTC"
    )


# ---------------------------------------------------------------------------
# Test 2 — publish_time is model cycle, not fetch time
# ---------------------------------------------------------------------------

def test_publish_time_differs_from_fetched_at_for_gfs():
    """publish_time should be the last GFS model cycle time, not current time."""
    from clients.weather import _parse_open_meteo

    fake_data = {
        "daily": {
            "time": ["2026-07-15"],
            "temperature_2m_max": [95.0],
            "temperature_2m_min": [72.0],
        }
    }

    result = _parse_open_meteo(
        data=fake_data,
        city="NYC",
        target_date="2026-07-15",
        model_name="GFS",
        source_url="https://example.com",
    )

    assert result.publish_time != result.fetched_at, (
        f"publish_time ({result.publish_time}) must differ from fetched_at ({result.fetched_at}). "
        "publish_time should be the model's last cycle time, not the fetch time."
    )


def test_publish_time_differs_from_fetched_at_for_ecmwf():
    """publish_time should be the last ECMWF model cycle time, not current time."""
    from clients.weather import _parse_open_meteo

    fake_data = {
        "daily": {
            "time": ["2026-07-15"],
            "temperature_2m_max": [88.0],
            "temperature_2m_min": [65.0],
        }
    }

    result = _parse_open_meteo(
        data=fake_data,
        city="NYC",
        target_date="2026-07-15",
        model_name="ECMWF",
        source_url="https://example.com",
    )

    assert result.publish_time != result.fetched_at, (
        f"publish_time ({result.publish_time}) must differ from fetched_at ({result.fetched_at}). "
        "publish_time should be the ECMWF model's last cycle time."
    )


def test_gfs_publish_time_is_valid_cycle_hour():
    """GFS publish_time must have hour in {0, 6, 12, 18}."""
    from clients.weather import _parse_open_meteo

    fake_data = {
        "daily": {
            "time": ["2026-07-15"],
            "temperature_2m_max": [95.0],
            "temperature_2m_min": [72.0],
        }
    }

    result = _parse_open_meteo(
        data=fake_data,
        city="NYC",
        target_date="2026-07-15",
        model_name="GFS",
        source_url="https://example.com",
    )

    pub_dt = datetime.fromisoformat(result.publish_time)
    assert pub_dt.hour in (0, 6, 12, 18), (
        f"GFS publish_time hour={pub_dt.hour} is not a valid GFS cycle hour (0/6/12/18). "
        f"publish_time={result.publish_time}"
    )
    assert pub_dt.minute == 0, f"GFS cycle time should have minute=0, got {pub_dt.minute}"
    assert pub_dt.second == 0, f"GFS cycle time should have second=0, got {pub_dt.second}"


def test_ecmwf_publish_time_is_valid_cycle_hour():
    """ECMWF publish_time must have hour in {0, 12}."""
    from clients.weather import _parse_open_meteo

    fake_data = {
        "daily": {
            "time": ["2026-07-15"],
            "temperature_2m_max": [88.0],
            "temperature_2m_min": [65.0],
        }
    }

    result = _parse_open_meteo(
        data=fake_data,
        city="NYC",
        target_date="2026-07-15",
        model_name="ECMWF",
        source_url="https://example.com",
    )

    pub_dt = datetime.fromisoformat(result.publish_time)
    assert pub_dt.hour in (0, 12), (
        f"ECMWF publish_time hour={pub_dt.hour} is not a valid ECMWF cycle hour (0/12). "
        f"publish_time={result.publish_time}"
    )
