"""
clients/nws_gfs_fallback.py — NOAA NWS point-forecast fallback for US cities.

Used as a GFS provider of last resort when Open-Meteo is unavailable.
The NWS Gridded Forecast API (api.weather.gov) provides daily temperature
forecasts based on NWS Model Output Statistics applied to GFS.

Coverage: US cities only (NWS API covers CONUS, AK, HI, PR).
Non-US cities fall through to the original error.

API: https://api.weather.gov/points/{lat},{lon} → forecast URL
     GET {forecastURL} → periods with temperature highs
Auth: None (free, no key required).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Optional

import requests
from requests.exceptions import ConnectionError, SSLError, Timeout

from shared.types import ModelForecast

log = logging.getLogger(__name__)

_NWS_BASE = "https://api.weather.gov"
_TIMEOUT = 15  # seconds
_RETRY_DELAYS = (2, 5)

# US cities that NWS API covers (lat/lon inside CONUS/AK/HI/PR)
_US_CITY_CODES = {
    "NYC", "CHI", "MIA", "LA", "DC", "SF", "HOU", "BOS", "DAL",
    "ATL", "SEA", "DEN", "AUS", "PHI", "PHX", "TOR",
}


def _nws_get(url: str) -> dict:
    """GET with retry and NWS-friendly User-Agent header."""
    headers = {"User-Agent": "WeatherTradingBot/1.0 (automated-research)"}
    last_exc: Exception | None = None
    for delay in [0] + list(_RETRY_DELAYS):
        if delay:
            time.sleep(delay)
        try:
            resp = requests.get(url, headers=headers, timeout=_TIMEOUT)
            resp.raise_for_status()
            return resp.json()
        except (SSLError, ConnectionError, Timeout) as exc:
            last_exc = exc
            continue
        except Exception:
            raise
    raise last_exc  # type: ignore[misc]


def fetch_gfs_fallback(city: str, target_date: str, lat: float, lon: float) -> Optional[ModelForecast]:
    """
    Fetch high temperature from NWS point-forecast API as GFS fallback.

    Args:
        city:         City code (e.g. "NYC").
        target_date:  ISO date "YYYY-MM-DD".
        lat, lon:     Airport coordinates.

    Returns:
        ModelForecast with model_name="GFS_NWS" or None on failure.
    """
    if city not in _US_CITY_CODES:
        log.debug("[nws_fallback] NWS API only covers US cities; skipping %s", city)
        return None

    try:
        # Step 1: resolve point to get gridpoint metadata
        points_url = f"{_NWS_BASE}/points/{lat:.4f},{lon:.4f}"
        meta = _nws_get(points_url)
        forecast_url = meta.get("properties", {}).get("forecast")
        if not forecast_url:
            log.warning("[nws_fallback] No forecast URL in NWS points response for %s", city)
            return None

        # Step 2: fetch daily forecast periods
        forecast_data = _nws_get(forecast_url)
        periods = forecast_data.get("properties", {}).get("periods", [])

        # Find the daytime high for target_date
        predicted_high_f = _extract_high_for_date(periods, target_date)
        if predicted_high_f is None:
            log.warning("[nws_fallback] No daytime high found for %s on %s", city, target_date)
            return None

        now = datetime.now(timezone.utc).isoformat()
        return ModelForecast(
            model_name="GFS_NWS",
            city=city,
            target_date=target_date,
            predicted_high_f=predicted_high_f,
            predicted_low_f=None,
            run_id="nws_fallback",
            publish_time=now,
            source_url=forecast_url,
            fetched_at=now,
        )

    except Exception as exc:
        log.warning("[nws_fallback] Failed to fetch NWS forecast for %s: %s", city, exc)
        return None


def _extract_high_for_date(periods: list[dict], target_date: str) -> Optional[float]:
    """
    Find the daytime high temperature for target_date from NWS periods.

    NWS periods are 12h blocks labeled isDaytime=True/False.
    We want the daytime period whose startTime falls on target_date.
    """
    for period in periods:
        if not period.get("isDaytime", False):
            continue
        start = period.get("startTime", "")
        if not start.startswith(target_date):
            continue
        temp = period.get("temperature")
        unit = period.get("temperatureUnit", "F")
        if temp is None:
            continue
        temp_f = float(temp) if unit == "F" else float(temp) * 9.0 / 5.0 + 32.0
        return temp_f
    return None
