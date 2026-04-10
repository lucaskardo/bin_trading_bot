#!/usr/bin/env python3
"""
Download historical forecast + actual temperature data from Open-Meteo APIs.
Stores in data/backtest.db for walk-forward backtesting.

Data sources (free, no auth):
  Historical Forecast API: https://historical-forecast-api.open-meteo.com/v1/forecast
  Archive API:             https://archive-api.open-meteo.com/v1/archive

Usage:
    python3 scripts/backfill_historical.py                               # last 90 days, all cities
    python3 scripts/backfill_historical.py --days 30                     # last 30 days
    python3 scripts/backfill_historical.py --cities NYC CHI              # specific cities
    python3 scripts/backfill_historical.py --start 2026-01-01 --end 2026-03-28
    python3 scripts/backfill_historical.py --days 3 --cities NYC --db data/backtest.db
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))
from clients.weather import CITY_COORDS

HIST_FORECAST_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
MODELS = ["gfs_seamless", "ecmwf_ifs04", "icon_seamless"]
TIMEOUT = 30
RATE_LIMIT_S = 1.0


def _c_to_f(c: float) -> float:
    return c * 9.0 / 5.0 + 32.0


def open_backtest_db(db_path: str) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS forecasts (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id         TEXT,
            city              TEXT NOT NULL,
            target_date       TEXT NOT NULL,
            model_name        TEXT NOT NULL,
            predicted_high_f  REAL NOT NULL,
            predicted_low_f   REAL,
            confidence        REAL,
            ensemble_members_json TEXT,
            run_id            TEXT,
            publish_time      TEXT,
            source_url        TEXT,
            fetched_at        TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS settlement_cache (
            city          TEXT NOT NULL,
            target_date   TEXT NOT NULL,
            actual_high_f REAL NOT NULL,
            station       TEXT NOT NULL,
            source_url    TEXT,
            fetched_at    TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (city, target_date)
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_fc_dedup
            ON forecasts(city, target_date, model_name, run_id);

        CREATE INDEX IF NOT EXISTS idx_fc_city_date
            ON forecasts(city, target_date);

        CREATE INDEX IF NOT EXISTS idx_sc_city_date
            ON settlement_cache(city, target_date);
    """)
    conn.commit()
    return conn


def _fetch_model_forecasts(
    lat: float, lon: float, start_date: str, end_date: str, model: str
) -> dict[str, float]:
    """Return {date: temp_f} from the historical forecast API for one model."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": start_date,
        "end_date": end_date,
        "models": model,
        "daily": "temperature_2m_max",
        "timezone": "UTC",
    }
    resp = requests.get(HIST_FORECAST_URL, params=params, timeout=TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    daily = data.get("daily", {})
    times = daily.get("time", [])
    temps_c = daily.get("temperature_2m_max", [])
    return {t: _c_to_f(c) for t, c in zip(times, temps_c) if c is not None}


def _fetch_actuals(
    lat: float, lon: float, start_date: str, end_date: str
) -> dict[str, float]:
    """Return {date: temp_f} of observed daily max from the archive API."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": start_date,
        "end_date": end_date,
        "daily": "temperature_2m_max",
        "timezone": "UTC",
    }
    resp = requests.get(ARCHIVE_URL, params=params, timeout=TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    daily = data.get("daily", {})
    times = daily.get("time", [])
    temps_c = daily.get("temperature_2m_max", [])
    return {t: _c_to_f(c) for t, c in zip(times, temps_c) if c is not None}


def _store_forecasts(
    conn: sqlite3.Connection,
    city: str,
    model: str,
    lat: float,
    lon: float,
    forecast_map: dict[str, float],
) -> int:
    """Insert forecast rows; returns count of new rows written."""
    fetched_at = datetime.now(timezone.utc).isoformat()
    inserted = 0
    for target_date, temp_f in sorted(forecast_map.items()):
        # Simulate 48-hour lead: forecast was "published" 2 days before target
        publish_dt = date.fromisoformat(target_date) - timedelta(days=2)
        publish_time = f"{publish_dt.isoformat()}T00:00:00+00:00"
        run_id = f"{publish_dt.strftime('%Y%m%d')}00"
        source_url = (
            f"{HIST_FORECAST_URL}?latitude={lat}&longitude={lon}"
            f"&models={model}&start_date={target_date}&end_date={target_date}"
        )
        try:
            conn.execute(
                """INSERT OR IGNORE INTO forecasts
                   (city, target_date, model_name, predicted_high_f,
                    run_id, publish_time, source_url, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (city, target_date, model, round(temp_f, 2),
                 run_id, publish_time, source_url, fetched_at),
            )
            inserted += conn.execute("SELECT changes()").fetchone()[0]
        except sqlite3.IntegrityError:
            pass
    conn.commit()
    return inserted


def _store_actuals(
    conn: sqlite3.Connection,
    city: str,
    actual_map: dict[str, float],
) -> int:
    """Insert settlement_cache rows; returns count of new rows written."""
    fetched_at = datetime.now(timezone.utc).isoformat()
    inserted = 0
    for target_date, temp_f in sorted(actual_map.items()):
        try:
            conn.execute(
                """INSERT OR IGNORE INTO settlement_cache
                   (city, target_date, actual_high_f, station, source_url, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (city, target_date, round(temp_f, 2),
                 f"{city}_ARCHIVE", ARCHIVE_URL, fetched_at),
            )
            inserted += conn.execute("SELECT changes()").fetchone()[0]
        except sqlite3.IntegrityError:
            pass
    conn.commit()
    return inserted


def backfill(
    db_path: str,
    cities: list[str],
    start_date: str,
    end_date: str,
) -> None:
    conn = open_backtest_db(db_path)
    expected_days = (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days + 1
    total_fc = 0
    total_ac = 0

    for city in cities:
        lat, lon = CITY_COORDS[city]
        print(f"\n[{city}] {start_date} → {end_date}  ({expected_days} days, lat={lat}, lon={lon})")

        # --- historical forecasts (one request per model) ---
        for model in MODELS:
            existing = conn.execute(
                "SELECT COUNT(*) FROM forecasts "
                "WHERE city=? AND model_name=? AND target_date BETWEEN ? AND ?",
                (city, model, start_date, end_date),
            ).fetchone()[0]
            if existing >= expected_days:
                print(f"  {model}: {existing}/{expected_days} rows already present, skipping")
                continue
            try:
                print(f"  {model}: fetching ...", end=" ", flush=True)
                fc_map = _fetch_model_forecasts(lat, lon, start_date, end_date, model)
                n = _store_forecasts(conn, city, model, lat, lon, fc_map)
                print(f"{len(fc_map)} days fetched, {n} new rows stored")
                total_fc += n
            except Exception as exc:
                print(f"ERROR: {exc}")
            time.sleep(RATE_LIMIT_S)

        # --- actuals ---
        existing_ac = conn.execute(
            "SELECT COUNT(*) FROM settlement_cache "
            "WHERE city=? AND target_date BETWEEN ? AND ?",
            (city, start_date, end_date),
        ).fetchone()[0]
        if existing_ac >= expected_days:
            print(f"  actuals: {existing_ac}/{expected_days} rows already present, skipping")
        else:
            try:
                print(f"  actuals: fetching ...", end=" ", flush=True)
                ac_map = _fetch_actuals(lat, lon, start_date, end_date)
                n = _store_actuals(conn, city, ac_map)
                print(f"{len(ac_map)} days fetched, {n} new rows stored")
                total_ac += n
            except Exception as exc:
                print(f"ERROR: {exc}")
            time.sleep(RATE_LIMIT_S)

    conn.close()
    print(f"\n=== BACKFILL COMPLETE ===")
    print(f"Forecast rows stored : {total_fc}")
    print(f"Actual rows stored   : {total_ac}")
    print(f"Database             : {db_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill historical weather data into backtest DB"
    )
    parser.add_argument("--db", default="data/backtest.db", help="Database path")
    parser.add_argument("--days", type=int, default=90, help="Last N days (default 90)")
    parser.add_argument("--start", help="Start date YYYY-MM-DD (overrides --days)")
    parser.add_argument("--end", help="End date YYYY-MM-DD (overrides --days)")
    parser.add_argument("--cities", nargs="+", help="City codes (default: all)")
    args = parser.parse_args()

    # Resolve date range
    if args.start and args.end:
        start_str = args.start
        end_str = args.end
    else:
        # Archive API lags ~3 days; historical forecast API also needs some buffer
        end_dt = date.today() - timedelta(days=3)
        start_dt = end_dt - timedelta(days=args.days - 1)
        start_str = start_dt.isoformat()
        end_str = end_dt.isoformat()

    # Resolve cities
    all_cities = sorted(CITY_COORDS.keys())
    if args.cities:
        invalid = [c for c in args.cities if c not in CITY_COORDS]
        if invalid:
            print(f"ERROR: Unknown city codes: {invalid}", file=sys.stderr)
            sys.exit(1)
        cities = args.cities
    else:
        cities = all_cities

    print(f"Backfill: {len(cities)} cities × {start_str} → {end_str}")
    print(f"Models  : {', '.join(MODELS)}")
    print(f"Database: {args.db}")
    backfill(args.db, cities, start_str, end_str)


if __name__ == "__main__":
    main()
