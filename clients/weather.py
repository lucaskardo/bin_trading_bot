"""
Weather data client — fetches multi-model forecasts and stores them with lineage.

Supported models (all via Open-Meteo free API, no key required):
  GFS     — NOAA Global Forecast System
  ECMWF   — European Centre (IFS open data)
  ICON    — DWD ICON global
  AROME   — Météo-France limited area (Europe only; falls back gracefully)

run_id convention: content-hash of (model_name, city, target_date, high_f, low_f).
Same API data → same run_id (stable within a model cycle).
Different forecast values → different run_id (new model run detected).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import requests
from requests.exceptions import SSLError, ConnectionError, Timeout

from shared.types import ModelForecast

# --------------------------------------------------------------------------- #
# Transient retry helper
# --------------------------------------------------------------------------- #
_RETRY_DELAYS = (1, 3)  # seconds between attempts 1→2, 2→3
_RETRYABLE = (SSLError, ConnectionError, Timeout)
_RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}


def _get_with_retry(url: str, params: dict, timeout: int) -> requests.Response:
    """GET with bounded retries for transient transport and provider-throttle errors."""
    last_exc: Exception | None = None
    for attempt, delay in enumerate([0] + list(_RETRY_DELAYS)):
        if delay:
            time.sleep(delay)
        try:
            resp = requests.get(url, params=params, timeout=timeout)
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


# --------------------------------------------------------------------------- #
# City → lat/lon lookup
# --------------------------------------------------------------------------- #
CITY_COORDS: dict[str, tuple[float, float]] = {
    # US cities — airport station coordinates (Polymarket resolves here)
    "NYC": (40.7769, -73.8740),   # LaGuardia Airport (KLGA)
    "CHI": (41.9742, -87.9073),   # O'Hare Intl (KORD) — 25km from downtown
    "MIA": (25.7959, -80.2870),   # Miami Intl (KMIA)
    "LA":  (33.9425, -118.4081),  # LAX (KLAX)
    "DC":  (38.8512, -77.0402),   # Reagan National (KDCA)
    "SF":  (37.6213, -122.3790),  # SFO (KSFO)
    "HOU": (29.9844, -95.3414),   # George Bush Intl (KIAH) — 25km from downtown
    "BOS": (42.3656, -71.0096),   # Logan Intl (KBOS)
    "DAL": (32.8998, -97.0403),   # DFW Intl (KDFW) — 27km from downtown
    "ATL": (33.6407, -84.4277),   # Hartsfield-Jackson (KATL)
    "SEA": (47.4502, -122.3088),  # Sea-Tac Intl (KSEA)
    "DEN": (39.8561, -104.6737),  # Denver Intl (KDEN)
    "AUS": (30.1945, -97.6699),   # Austin-Bergstrom (KAUS)
    "PHI": (39.8721, -75.2411),   # Philadelphia Intl (KPHL)
    "PHX": (33.4373, -112.0078),  # Sky Harbor (KPHX)
    # Europe — airport stations
    "LON": (51.4700, -0.4543),    # Heathrow (EGLL) — 23km from central London
    "PAR": (49.0097, 2.5479),     # Charles de Gaulle (LFPG) — 22km from Paris
    "MUN": (48.3537, 11.7750),    # Munich Airport (EDDM)
    "IST": (41.2608, 28.7419),    # Istanbul Airport (LTFM)
    "ANK": (40.1281, 32.9951),    # Esenboga Airport (LTAC)
    # East Asia — airport stations
    "SEO": (37.4602, 126.4407),   # Incheon Intl (RKSI) — 49km from Seoul!
    "TYO": (35.5494, 139.7798),   # Haneda Airport (RJTT)
    "HKG": (22.3080, 113.9185),   # Hong Kong Intl (VHHH)
    "SHA": (31.1434, 121.8052),   # Pudong Intl (ZSPD)
    "TPE": (25.0777, 121.2327),   # Taoyuan Intl (RCTP)
    "BEJ": (40.0799, 116.6031),   # Beijing Capital (ZBAA)
    "CQG": (29.7193, 106.6417),   # Chongqing Jiangbei (ZUCK)
    "SZX": (22.6393, 113.8107),   # Shenzhen Baoan (ZGSZ)
    "WUH": (30.7838, 114.2081),   # Wuhan Tianhe (ZHHH)
    # Americas
    "TOR": (43.6772, -79.6306),   # Toronto Pearson (CYYZ)
    "BUE": (-34.8222, -58.5358),  # Ezeiza Intl (SAEZ)
    "SAO": (-23.4356, -46.4731),  # Guarulhos Intl (SBGR)
    # Oceania
    "AKL": (-37.0082, 174.7850),  # Auckland Airport (NZAA)
    "WEL": (-41.3272, 174.8053),  # Wellington Airport (NZWN)
}

# ICAO station codes — maps city code to Weather Underground station used by Polymarket for settlement
STATION_ICAO: dict[str, str] = {
    "NYC": "KLGA", "CHI": "KORD", "MIA": "KMIA", "LA": "KLAX",
    "DC": "KDCA", "SF": "KSFO", "HOU": "KIAH", "BOS": "KBOS",
    "DAL": "KDFW", "ATL": "KATL", "SEA": "KSEA", "DEN": "KDEN",
    "AUS": "KAUS", "PHI": "KPHL", "PHX": "KPHX",
    "LON": "EGLL", "PAR": "LFPG", "MUN": "EDDM",
    "IST": "LTFM", "ANK": "LTAC",
    "SEO": "RKSI", "TYO": "RJTT", "HKG": "VHHH", "SHA": "ZSPD",
    "TPE": "RCTP", "BEJ": "ZBAA", "CQG": "ZUCK", "SZX": "ZGSZ",
    "WUH": "ZHHH",
    "TOR": "CYYZ", "BUE": "SAEZ", "SAO": "SBGR",
    "AKL": "NZAA", "WEL": "NZWN",
}

# Verified settlement station sources — (station_icao, verification_source)
# "verified" means the station has been manually confirmed against Polymarket/Kalshi
# settlement rules. Unverified cities will trigger a warning at signal generation time.
SETTLEMENT_STATION_SOURCE: dict[str, tuple[str, str]] = {
    "NYC": ("KLGA", "polymarket_rules_2024"),
    "CHI": ("KORD", "polymarket_rules_2024"),
    "MIA": ("KMIA", "polymarket_rules_2024"),
    "LA":  ("KLAX", "polymarket_rules_2024"),
    "DC":  ("KDCA", "polymarket_rules_2024"),
    "SF":  ("KSFO", "polymarket_rules_2024"),
    "HOU": ("KIAH", "polymarket_rules_2024"),
    "BOS": ("KBOS", "polymarket_rules_2024"),
    "DAL": ("KDFW", "polymarket_rules_2024"),
    "ATL": ("KATL", "polymarket_rules_2024"),
    "SEA": ("KSEA", "polymarket_rules_2024"),
    "DEN": ("KDEN", "polymarket_rules_2024"),
    "AUS": ("KAUS", "polymarket_rules_2024"),
    "PHI": ("KPHL", "polymarket_rules_2024"),
    "PHX": ("KPHX", "polymarket_rules_2024"),
    "LON": ("EGLL", "kalshi_rules_2024"),
    "PAR": ("LFPG", "kalshi_rules_2024"),
    "MUN": ("EDDM", "kalshi_rules_2024"),
    "TOR": ("CYYZ", "polymarket_rules_2024"),
}


def warn_if_unverified_station(city: str) -> None:
    """Log a warning if the city does not have a verified settlement station mapping."""
    import logging
    if city not in SETTLEMENT_STATION_SOURCE:
        logging.getLogger(__name__).warning(
            "[weather] Settlement station not verified for city=%s — "
            "confirm station mapping before trading this market.",
            city,
        )


# Open-Meteo model IDs
_OM_MODELS: dict[str, str] = {
    "GFS":   "gfs_seamless",
    "ECMWF": "ecmwf_ifs025",
    "ICON":  "icon_seamless",
    "AROME": "meteofrance_arome_france_hd",
}

_OM_BASE = "https://api.open-meteo.com/v1/forecast"
_REQUEST_TIMEOUT = 20  # seconds

# Allow test override of DB path
_DB_PATH_OVERRIDE: Path | None = None


class WeatherFetchError(Exception):
    """Raised when a model fetch fails and no fallback is available."""


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

def fetch_all_models(city: str, target_date: str) -> list[ModelForecast]:
    """
    Fetch forecasts from all supported models for *city* on *target_date*.

    Failures for individual models are silently skipped (logged to stderr).
    Returns whatever models succeeded — caller should check len() > 0.

    All returned ModelForecast objects have run_id, publish_time, and
    source_url populated (lineage complete).

    Provider resilience: if Open-Meteo GFS fails for a US city, NOAA NWS
    point-forecast API (api.weather.gov) is tried as a GFS fallback.
    """
    if city not in CITY_COORDS:
        raise KeyError(f"Unknown city '{city}'. Add it to CITY_COORDS.")

    results: list[ModelForecast] = []
    _gfs_succeeded = False

    for model_name in ["GFS", "ECMWF", "ICON"]:
        try:
            forecast = fetch_model(city, target_date, model_name)
            results.append(forecast)
            if model_name == "GFS":
                _gfs_succeeded = True
        except Exception as exc:
            import sys
            print(f"[weather] {model_name} fetch failed for {city}: {exc}", file=sys.stderr)

    # AROME only covers Western Europe (Météo-France HD domain).
    # IST/ANK return 400 (Turkey outside domain). MUN verified OK.
    if city in {"LON", "PAR", "MUN"}:
        try:
            forecast = fetch_model(city, target_date, "AROME")
            results.append(forecast)
        except Exception as exc:
            import sys
            print(f"[weather] AROME fetch failed for {city}: {exc}", file=sys.stderr)

    # NOAA NWS fallback for US cities when Open-Meteo GFS fails
    if not _gfs_succeeded:
        try:
            from clients.nws_gfs_fallback import fetch_gfs_fallback
            lat, lon = CITY_COORDS[city]
            fallback = fetch_gfs_fallback(city, target_date, lat, lon)
            if fallback is not None:
                import sys
                print(f"[weather] Using NWS GFS fallback for {city}", file=sys.stderr)
                results.append(fallback)
        except Exception as exc:
            import sys
            print(f"[weather] NWS GFS fallback failed for {city}: {exc}", file=sys.stderr)

    return results


def fetch_model(city: str, target_date: str, model_name: str) -> ModelForecast:
    """
    Fetch a single model's forecast and return a fully-populated ModelForecast.

    Raises WeatherFetchError on failure.
    """
    if city not in CITY_COORDS:
        raise KeyError(f"Unknown city '{city}'.")
    if model_name not in _OM_MODELS:
        raise KeyError(f"Unknown model '{model_name}'.")

    lat, lon = CITY_COORDS[city]
    om_model = _OM_MODELS[model_name]

    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "temperature_2m_max,temperature_2m_min",
        "temperature_unit": "fahrenheit",
        "timezone": "UTC",
        "start_date": target_date,
        "end_date": target_date,
        "models": om_model,
        # Ask upstream for richer ensemble-like metadata when supported; the
        # parser gracefully ignores these fields when the provider omits them.
        "hourly": "temperature_2m",
    }

    try:
        resp = _get_with_retry(_OM_BASE, params=params, timeout=_REQUEST_TIMEOUT)
        data = resp.json()
    except Exception as exc:
        raise WeatherFetchError(f"HTTP error fetching {model_name} for {city}: {exc}") from exc

    forecast = _parse_open_meteo(data, city, target_date, model_name, resp.url)
    return forecast


def fetch_and_store(
    city: str,
    target_date: str,
    conn: sqlite3.Connection | None = None,
    source_env: str = "paper",
) -> list[ModelForecast]:
    """
    Fetch all models and persist each to the forecasts table.

    Returns the list of successfully stored forecasts.
    """
    forecasts = fetch_all_models(city, target_date)
    db_conn = conn or _get_db_conn()
    if db_conn is not None:
        for f in forecasts:
            _store_forecast(f, db_conn, source_env=source_env)
        if conn is None:
            db_conn.close()
    return forecasts


# --------------------------------------------------------------------------- #
# Model cycle time
# --------------------------------------------------------------------------- #

def _derive_model_cycle_time(model_name: str) -> str:
    """Return the ISO timestamp of the most recently available model cycle.

    Model schedules (cycle start → data availability delay):
      GFS:   00/06/12/18z, available ~4.5h after cycle start
      ECMWF: 00/12z,       available ~7h after cycle start
      ICON:  00/06/12/18z, available ~4h after cycle start
      AROME: 00/06/12/18z, available ~4h after cycle start (treated like ICON)
    """
    from datetime import timedelta

    now_utc = datetime.now(timezone.utc)

    model_upper = model_name.upper()
    if model_upper == "ECMWF":
        cycle_hours = [0, 12]
        delay_hours = 7.0
    elif model_upper == "GFS":
        cycle_hours = [0, 6, 12, 18]
        delay_hours = 4.5
    else:
        # ICON, AROME, and any other model: treat like ICON
        cycle_hours = [0, 6, 12, 18]
        delay_hours = 4.0

    # Walk backwards through today and yesterday to find the latest available cycle
    for days_back in range(2):
        check_date = now_utc.date() - timedelta(days=days_back)
        for cycle_h in sorted(cycle_hours, reverse=True):
            cycle_utc = datetime(
                check_date.year, check_date.month, check_date.day,
                cycle_h, 0, 0, tzinfo=timezone.utc
            )
            available_at = cycle_utc + timedelta(hours=delay_hours)
            if available_at <= now_utc:
                return cycle_utc.isoformat()

    # Fallback: oldest possible cycle (should never reach here in practice)
    return datetime(now_utc.year, now_utc.month, now_utc.day, 0, 0, 0,
                    tzinfo=timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

def _parse_open_meteo(
    data: dict[str, Any],
    city: str,
    target_date: str,
    model_name: str,
    source_url: str,
) -> ModelForecast:
    """Extract high/low temps and build lineage from Open-Meteo response."""
    try:
        daily = data["daily"]
        dates = daily["time"]
        highs = daily["temperature_2m_max"]
        lows = daily["temperature_2m_min"]
    except KeyError as exc:
        raise WeatherFetchError(f"Unexpected Open-Meteo response structure: {exc}") from exc

    if target_date not in dates:
        raise WeatherFetchError(
            f"target_date {target_date} not in Open-Meteo response for {city}/{model_name}. "
            f"Available dates: {dates}"
        )

    idx = dates.index(target_date)
    high_f = highs[idx]
    low_f = lows[idx] if lows else None

    if high_f is None:
        raise WeatherFetchError(
            f"Open-Meteo returned null high temp for {city}/{model_name} on {target_date}"
        )

    # run_id: content-hash of forecast data so that identical API responses
    # (same model cycle) always produce the same run_id, and a real model update
    # (different predicted value) produces a different run_id.
    _low_str = f"{float(low_f):.4f}" if low_f is not None else "none"
    _hash_input = f"{model_name}:{city}:{target_date}:{float(high_f):.4f}:{_low_str}"
    run_id = hashlib.sha256(_hash_input.encode()).hexdigest()[:16]
    now_utc = datetime.now(timezone.utc)
    publish_time = _derive_model_cycle_time(model_name)
    fetched_at = now_utc.isoformat()

    return ModelForecast(
        model_name=model_name,
        city=city,
        target_date=target_date,
        predicted_high_f=float(high_f),
        predicted_low_f=float(low_f) if low_f is not None else None,
        confidence=None,
        ensemble_members_f=_extract_ensemble_members(data, target_date),
        run_id=run_id,
        publish_time=publish_time,
        source_url=source_url,
        fetched_at=fetched_at,
    )


# --------------------------------------------------------------------------- #
# Ensemble extraction
# --------------------------------------------------------------------------- #

def _extract_ensemble_members(data: dict[str, Any], target_date: str) -> list[float] | None:
    """Best-effort extraction of true ensemble-member daily highs from provider payloads.

    Supports a few lightweight shapes without assuming a single upstream schema:
      1. daily.temperature_2m_max_member_* arrays
      2. daily.temperature_2m_max_members as list[list|float]
      3. top-level ensemble_members / ensemble_members_f

    Returns a flat list of Fahrenheit daily-high members for target_date, or None.
    """
    members: list[float] = []
    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    try:
        idx = dates.index(target_date)
    except ValueError:
        idx = 0

    # Shape 1: member-specific daily keys
    for key, values in daily.items():
        if not isinstance(key, str) or "temperature_2m_max" not in key or "member" not in key:
            continue
        if isinstance(values, list) and len(values) > idx and values[idx] is not None:
            try:
                members.append(float(values[idx]))
            except Exception:
                pass

    # Shape 2: nested daily member matrix
    nested = daily.get("temperature_2m_max_members")
    if isinstance(nested, list):
        for item in nested:
            try:
                if isinstance(item, list) and len(item) > idx and item[idx] is not None:
                    members.append(float(item[idx]))
                elif item is not None:
                    members.append(float(item))
            except Exception:
                pass

    # Shape 3: top-level simple arrays
    for key in ("ensemble_members_f", "ensemble_members"):
        vals = data.get(key)
        if isinstance(vals, list):
            for item in vals:
                try:
                    if isinstance(item, list) and len(item) > idx and item[idx] is not None:
                        members.append(float(item[idx]))
                    elif item is not None:
                        members.append(float(item))
                except Exception:
                    pass

    out = [m for m in members if isinstance(m, float)]
    return out or None


# --------------------------------------------------------------------------- #
# GFS 31-member ensemble (separate endpoint from regular forecast)
# --------------------------------------------------------------------------- #

_ENSEMBLE_BASE = "https://ensemble-api.open-meteo.com/v1/ensemble"


def fetch_gfs_ensemble(city: str, target_date: str) -> dict | None:
    """
    Fetch all 31 GFS ensemble members for city on target_date.

    Uses a separate Open-Meteo endpoint that actually returns individual members
    (the regular /v1/forecast endpoint does NOT return members).

    Returns dict with:
        members: list[float]  — 31 daily high temperatures in °F
        mean:    float        — ensemble mean
        std:     float        — ensemble spread (key uncertainty signal)
        p10:     float        — 10th percentile
        p90:     float        — 90th percentile
        count:   int          — number of members returned (expect 31)
    Returns None on any error.
    """
    if city not in CITY_COORDS:
        return None

    from datetime import date
    try:
        td = date.fromisoformat(target_date)
        if td < date.today():
            return None  # past date — ensemble can't forecast the past
    except ValueError:
        return None

    lat, lon = CITY_COORDS[city]
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "temperature_2m_max",
        "temperature_unit": "fahrenheit",
        "timezone": "UTC",
        "start_date": target_date,
        "end_date": target_date,
        "models": "gfs_seamless",
    }

    try:
        resp = requests.get(_ENSEMBLE_BASE, params=params, timeout=_REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        import sys
        print(f"[weather] GFS ensemble failed for {city}/{target_date}: {exc}", file=sys.stderr)
        return None

    # Members come back as keys: temperature_2m_max_member_00 ... _30
    daily = data.get("daily", {})
    dates = daily.get("time", [])
    try:
        idx = dates.index(target_date)
    except ValueError:
        return None

    members: list[float] = []
    for key, values in daily.items():
        if (
            isinstance(key, str)
            and "temperature_2m_max" in key
            and "member" in key
            and isinstance(values, list)
            and len(values) > idx
            and values[idx] is not None
        ):
            try:
                members.append(float(values[idx]))
            except (TypeError, ValueError):
                pass

    if not members:
        return None

    import statistics
    s = sorted(members)
    return {
        "members": members,
        "mean":    statistics.mean(members),
        "std":     statistics.stdev(members) if len(members) > 1 else 0.0,
        "p10":     s[max(0, int(len(s) * 0.10))],
        "p90":     s[min(len(s) - 1, int(len(s) * 0.90))],
        "count":   len(members),
    }


def ensemble_prob(
    ensemble: dict,
    market_type: str,
    high_f: float | None,
    low_f: float | None = None,
) -> float | None:
    """
    Compute P(YES) directly from ensemble member count.
    This is more accurate than Gaussian estimation.

    market_type: "above" | "below" | "band"
    high_f:      threshold (for above/below) or upper bound (for band)
    low_f:       lower bound (for band only)
    """
    if not ensemble or not ensemble.get("members"):
        return None
    members = ensemble["members"]
    n = len(members)
    if n == 0:
        return None

    if market_type == "above" and high_f is not None:
        return sum(1 for m in members if m >= high_f) / n
    elif market_type == "below" and high_f is not None:
        return sum(1 for m in members if m < high_f) / n
    elif market_type == "band" and high_f is not None and low_f is not None:
        return sum(1 for m in members if low_f <= m < high_f) / n
    return None


# --------------------------------------------------------------------------- #
# SQLite persistence
# --------------------------------------------------------------------------- #

def _store_forecast(f: ModelForecast, conn: sqlite3.Connection, source_env: str = "paper") -> None:
    """Insert or update a ModelForecast in the forecasts table.

    ON CONFLICT updates fetched_at so it reflects the last polling time rather
    than being frozen at first-insert. The canonical freshness field (publish_time)
    is never overwritten — only the operational fetched_at field is updated.
    """
    conn.execute(
        """INSERT INTO forecasts
           (city, target_date, model_name, predicted_high_f, predicted_low_f,
            confidence, ensemble_members_json, run_id, publish_time, source_url, fetched_at, market_id, source_env)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(city, target_date, model_name, run_id)
           DO UPDATE SET fetched_at=excluded.fetched_at""",
        (
            f.city,
            f.target_date,
            f.model_name,
            f.predicted_high_f,
            f.predicted_low_f,
            f.confidence,
            json.dumps(list(f.ensemble_members_f or [])),
            f.run_id,
            f.publish_time,
            f.source_url,
            f.fetched_at,
            f.market_id,
            source_env,
        ),
    )
    conn.commit()


def _get_db_conn() -> sqlite3.Connection | None:
    try:
        if _DB_PATH_OVERRIDE is not None:
            db_path = _DB_PATH_OVERRIDE
        else:
            db_path = Path(__file__).parent.parent / "data" / "bot.db"
        if not db_path.exists():
            return None
        from state.db import _open_connection
        return _open_connection(db_path)
    except Exception:
        return None
