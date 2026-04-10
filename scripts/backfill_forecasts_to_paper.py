#!/usr/bin/env python3
"""
Backfill historical forecasts from Open-Meteo historical API into paper_bot.db.

API: https://historical-forecast-api.open-meteo.com/v1/forecast
Covers: last 45 days (dates strictly before today, since those have settlements)
Cities: CORE_CITIES (33 cities) using coordinates from CITY_COORDS
Models: GFS, ECMWF (with ifs025→ifs04 fallback), ICON

Run ID: simulates 48h lead — formatted as YYYYMMDD00 based on (target_date - 2 days)
source_env: 'backtest'
Rate limit: 1.0s between API calls. Batches full date range per city/model.
"""
from __future__ import annotations

import sqlite3
import time
from datetime import date, datetime, timedelta, timezone

import requests

from clients.weather import CITY_COORDS
from strategies.value_entry import CORE_CITIES

DB_PATH = "data/paper_bot.db"
HIST_API = "https://historical-forecast-api.open-meteo.com/v1/forecast"
DAYS_BACK = 45

# API model names → friendly names stored in paper_bot.db
MODELS_TO_TRY = [
    ("gfs_seamless", "GFS"),
    ("ecmwf_ifs025", "ECMWF"),   # newer; fall back to ecmwf_ifs04 on 400
    ("icon_seamless", "ICON"),
]

conn = sqlite3.connect(DB_PATH)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA busy_timeout=60000")

today = date.today()
start_date = today - timedelta(days=DAYS_BACK)
end_date = today - timedelta(days=1)  # exclude today

cities = sorted(CORE_CITIES)
total_inserted = 0
total_skipped = 0
call_count = 0

print(f"Backfilling forecasts: {len(cities)} cities × {len(MODELS_TO_TRY)} models")
print(f"Date range: {start_date} to {end_date} ({DAYS_BACK} days)")


def fetch_historical(api_model: str, lat: float, lon: float,
                     start: str, end: str) -> dict | None:
    """Fetch from historical API. Returns parsed JSON or None on error."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "temperature_2m_max",
        "temperature_unit": "fahrenheit",
        "timezone": "UTC",
        "start_date": start,
        "end_date": end,
        "models": api_model,
    }
    try:
        resp = requests.get(HIST_API, params=params, timeout=30)
        if resp.status_code == 400:
            return None  # signal caller to try fallback
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        print(f"    [warn] fetch error for {api_model}: {exc}")
        return None


def insert_forecast(city: str, target_date: str, model_name: str,
                    predicted_high_f: float, run_id: str,
                    publish_time: str, source_url: str) -> bool:
    """Insert one row; returns True if a new row was inserted."""
    conn.execute(
        """INSERT OR IGNORE INTO forecasts
           (city, target_date, model_name, predicted_high_f, run_id,
            publish_time, source_url, fetched_at, source_env)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'backtest')""",
        (
            city, target_date, model_name, predicted_high_f,
            run_id, publish_time, source_url,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    return conn.execute("SELECT changes()").fetchone()[0] > 0


for city in cities:
    if city not in CITY_COORDS:
        print(f"  [skip] {city} not in CITY_COORDS")
        continue
    lat, lon = CITY_COORDS[city]

    for api_model, model_name in MODELS_TO_TRY:
        call_count += 1
        if call_count > 1:
            time.sleep(1.0)

        # Try primary model name; fall back for ECMWF
        data = fetch_historical(api_model, lat, lon, start_date.isoformat(), end_date.isoformat())
        if data is None and api_model == "ecmwf_ifs025":
            print(f"  [fallback] {city} ECMWF ifs025 → ifs04")
            time.sleep(1.0)
            call_count += 1
            data = fetch_historical("ecmwf_ifs04", lat, lon, start_date.isoformat(), end_date.isoformat())

        if data is None:
            print(f"  [skip] {city}/{model_name} — no data")
            total_skipped += 1
            continue

        daily = data.get("daily", {})
        dates_list = daily.get("time", [])
        highs = daily.get("temperature_2m_max", [])

        if not dates_list or not highs:
            print(f"  [skip] {city}/{model_name} — empty response")
            total_skipped += 1
            continue

        batch_inserted = 0
        for dt_str, high_f in zip(dates_list, highs):
            if high_f is None:
                continue
            try:
                target_dt = date.fromisoformat(dt_str)
            except ValueError:
                continue

            # Run ID: simulate 48h lead
            run_date = target_dt - timedelta(days=2)
            run_id = f"{run_date.strftime('%Y%m%d')}00"
            publish_time = f"{run_date.isoformat()}T00:00:00+00:00"
            source_url = f"{HIST_API}?models={api_model}&latitude={lat}&longitude={lon}"

            if insert_forecast(city, dt_str, model_name, float(high_f),
                               run_id, publish_time, source_url):
                batch_inserted += 1

        conn.commit()
        total_inserted += batch_inserted
        total_skipped += (len(dates_list) - batch_inserted)
        print(f"  {city}/{model_name}: {batch_inserted} rows inserted ({len(dates_list)} dates)")

conn.commit()
final = conn.execute(
    "SELECT COUNT(*) FROM forecasts WHERE source_env='backtest'"
).fetchone()[0]
print(f"\nDone. Rows inserted this run: {total_inserted}")
print(f"Total backtest forecasts in DB: {final}")
conn.close()
