"""
GFS hourly nowcast client (formerly named hrrr.py).

NOTE: This module is NOT real HRRR data. It uses models=gfs_seamless from
Open-Meteo's standard /v1/forecast endpoint, which returns GFS hourly
temperature data — not the actual HRRR (High-Resolution Rapid Refresh) model.
Real HRRR would require a different data source. This module provides GFS
hourly intraday estimates useful for same-day contract nowcasting.

Strategy:
  - Fetch GFS hourly temperature for the target city/date
  - For a same-day contract: combine observed max-so-far with GFS forecast
    for remaining hours to estimate final daily high
  - Signal when GFS-implied probability significantly disagrees with
    current market price (delta > HRRR_MIN_EDGE threshold)

Data source: Open-Meteo forecast API, models=gfs_seamless (no API key required).
    https://api.open-meteo.com/v1/forecast?models=gfs_seamless&...

Fallback: if unavailable, returns None so callers can degrade gracefully.
"""

from __future__ import annotations

import sys
import time
from datetime import date, datetime, timezone
from typing import Any, Optional

import requests
from requests.exceptions import SSLError, ConnectionError, Timeout

_OM_URL = "https://api.open-meteo.com/v1/forecast"

# Minimum edge (model_prob - market_price) for HRRR signal to fire
HRRR_MIN_EDGE = 0.07

_RETRY_DELAYS = (1, 3)  # seconds between attempts
_RETRYABLE = (SSLError, ConnectionError, Timeout)
_RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}


def _get_with_retry(session: requests.Session, url: str, params: dict, timeout: int) -> requests.Response:
    """GET with bounded retries for transient transport and provider-throttle errors."""
    last_exc: Exception | None = None
    for attempt, delay in enumerate([0] + list(_RETRY_DELAYS)):
        if delay:
            time.sleep(delay)
        try:
            resp = session.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            return resp
        except _RETRYABLE as exc:
            last_exc = exc
            continue
        except requests.exceptions.HTTPError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in _RETRYABLE_HTTP_STATUS and attempt < len(_RETRY_DELAYS):
                last_exc = exc
                continue
            raise
        except Exception:
            raise
    raise last_exc  # type: ignore[misc]

# City coordinates (lat, lon) — same as in clients/weather.py
_CITY_COORDS: dict[str, tuple[float, float]] = {
    "NYC": (40.7128, -74.0060),
    "CHI": (41.8781, -87.6298),
    "LA":  (34.0522, -118.2437),
    "DC":  (38.9072, -77.0369),
    "SF":  (37.7749, -122.4194),
    "HOU": (29.7604, -95.3698),
    "MIA": (25.7617, -80.1918),
    "BOS": (42.3601, -71.0589),
    "DAL": (32.7767, -96.7970),
    "ATL": (33.7490, -84.3880),
    "SEA": (47.6062, -122.3321),
}


def fetch_hrrr_nowcast(
    city: str,
    target_date: str,
    session: Optional[requests.Session] = None,
    timeout: int = 10,
) -> Optional[dict[str, Any]]:
    """
    Fetch the HRRR-based temperature nowcast for a city on a given date.

    For same-day contracts:
      - Combines observed max-so-far (hours before now) with HRRR forecast
        for remaining hours to estimate the final daily high.

    For future-day contracts:
      - Returns the HRRR 24-hour max temperature directly.

    Args:
        city:        City code (e.g. "NYC").
        target_date: ISO date string (e.g. "2026-03-13").
        session:     Optional requests session for connection reuse.
        timeout:     HTTP timeout in seconds.

    Returns:
        Dict with keys:
            hrrr_high_f:      HRRR-implied daily high (°F)
            observed_max_f:   Max temperature observed so far today (or None)
            hours_remaining:  Hours left in the day at time of call
            source:           "hrrr_observed_blend" or "hrrr_forecast_only"
        Returns None on any error.
    """
    coords = _CITY_COORDS.get(city)
    if not coords:
        return None

    lat, lon = coords
    s = session or requests.Session()

    try:
        raw = _fetch_om_hrrr(s, lat, lon, target_date, timeout)
    except Exception as exc:
        print(f"[hrrr] fetch error for {city}/{target_date}: {exc}", file=sys.stderr)
        return None

    return _compute_nowcast(raw, target_date)


def hrrr_signal_edge(
    hrrr_high_f: float,
    threshold_f: float,
    base_std_f: float,
    market_price: float,
) -> float:
    """
    Compute the edge of a HRRR-based signal vs. current market price.

    Uses a simple normal distribution to convert HRRR temperature forecast
    to a probability, then computes (model_prob - market_price).

    Returns:
        Edge as float. Positive = market underpricing YES.
    """
    from math import erfc, sqrt
    z = (threshold_f - hrrr_high_f) / (base_std_f * sqrt(2))
    model_prob = max(1e-6, min(1 - 1e-6, 0.5 * erfc(z)))
    return model_prob - market_price


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _fetch_om_hrrr(
    session: requests.Session,
    lat: float,
    lon: float,
    target_date: str,
    timeout: int,
) -> dict:
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "temperature_2m",
        "temperature_unit": "fahrenheit",
        "models": "gfs_seamless",   # Open-Meteo best available hourly
        "start_date": target_date,
        "end_date": target_date,
        "timezone": "UTC",
    }
    resp = _get_with_retry(session, _OM_URL, params=params, timeout=timeout)
    return resp.json()


def _compute_nowcast(raw: dict, target_date: str) -> Optional[dict[str, Any]]:
    """Parse Open-Meteo hourly response and compute daily high estimate."""
    hourly = raw.get("hourly", {})
    times = hourly.get("time", [])
    temps = hourly.get("temperature_2m", [])

    if not times or not temps:
        return None

    # Filter to target date
    date_temps = [
        t for time_str, t in zip(times, temps)
        if time_str and time_str.startswith(target_date) and t is not None
    ]

    if not date_temps:
        return None

    now_utc = datetime.now(timezone.utc)
    target_dt = date.fromisoformat(target_date)
    is_today = (target_dt == now_utc.date())

    if is_today:
        # Split into observed (past hours) and forecast (future hours)
        current_hour_utc = now_utc.hour
        observed = [
            t for i, t in enumerate(date_temps) if i < current_hour_utc and t is not None
        ]
        remaining = [
            t for i, t in enumerate(date_temps) if i >= current_hour_utc and t is not None
        ]
        observed_max = max(observed) if observed else None
        forecast_max = max(remaining) if remaining else None

        # Daily high = max(observed so far, HRRR forecast for remaining)
        candidates = [x for x in [observed_max, forecast_max] if x is not None]
        if not candidates:
            return None
        hrrr_high_f = max(candidates)

        return {
            "hrrr_high_f": hrrr_high_f,
            "observed_max_f": observed_max,
            "hours_remaining": len(remaining),
            "source": "hrrr_observed_blend",
        }
    else:
        # Future day — use full HRRR 24h max
        valid = [t for t in date_temps if t is not None]
        if not valid:
            return None
        return {
            "hrrr_high_f": max(valid),
            "observed_max_f": None,
            "hours_remaining": 24,
            "source": "hrrr_forecast_only",
        }
