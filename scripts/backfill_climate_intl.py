#!/usr/bin/env python3
"""
Backfill climate_stats table for all cities using Open-Meteo Historical Archive.

Fetches 5 years of daily max temps (2020-2024) and computes per-month
mean_high_f and std_high_f. Populates the seasonal baseline used by
empirical_std_f and anomaly detection.

Usage:
    python3 scripts/backfill_climate_intl.py
    python3 scripts/backfill_climate_intl.py --cities IST TYO HKG SHA TPE
"""

from __future__ import annotations

import argparse
import sqlite3
import statistics
import time
from pathlib import Path

import requests

# Add project root to path
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from clients.weather import CITY_COORDS

_ARCHIVE_BASE = "https://archive-api.open-meteo.com/v1/archive"
_DB_PATH = Path(__file__).parent.parent / "data" / "bot.db"


def fetch_year_temps(city: str, year: int) -> list[tuple[int, float]]:
    """Fetch all daily max temps for a city/year. Returns list of (month, temp_f)."""
    lat, lon = CITY_COORDS[city]
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": f"{year}-01-01",
        "end_date": f"{year}-12-31",
        "daily": "temperature_2m_max",
        "temperature_unit": "fahrenheit",
        "timezone": "UTC",
    }
    resp = requests.get(_ARCHIVE_BASE, params=params, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    daily = data.get("daily", {})
    dates = daily.get("time", [])
    highs = daily.get("temperature_2m_max", [])
    result = []
    for date_str, temp in zip(dates, highs):
        if temp is not None:
            month = int(date_str[5:7])
            result.append((month, float(temp)))
    return result


def backfill_city(city: str, conn: sqlite3.Connection) -> None:
    """Fetch 5 years of data for city and insert into climate_stats."""
    by_month: dict[int, list[float]] = {m: [] for m in range(1, 13)}

    for year in range(2020, 2025):
        try:
            rows = fetch_year_temps(city, year)
            for month, temp_f in rows:
                by_month[month].append(temp_f)
        except Exception as exc:
            print(f"  [warn] {city} year {year} failed: {exc}")

    month_summaries = []
    for month in range(1, 13):
        temps = by_month[month]
        if not temps:
            continue
        mean_f = statistics.mean(temps)
        std_f = statistics.stdev(temps) if len(temps) > 1 else 0.0
        n_years = len(set(range(2020, 2025)))  # up to 5 years of data
        s = sorted(temps)
        p10_f = s[max(0, int(len(s) * 0.10))]
        p90_f = s[min(len(s) - 1, int(len(s) * 0.90))]
        month_summaries.append((month, mean_f, std_f, n_years))
        conn.execute(
            """INSERT OR REPLACE INTO climate_stats
               (city, month, mean_high_f, std_high_f, p10_high_f, p90_high_f, n_years)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (city, month, mean_f, std_f, p10_f, p90_f, n_years),
        )

    conn.commit()

    if month_summaries:
        summary = ", ".join(
            f"{m:>2}: mean={mf:.1f} std={sf:.1f}"
            for m, mf, sf, _ in month_summaries[:3]
        )
        print(f"Backfilled {city}: {summary}, ...")
    else:
        print(f"Backfilled {city}: no data")


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill climate_stats from Open-Meteo archive")
    parser.add_argument(
        "--cities", nargs="*", default=None,
        help="City codes to backfill (default: all CITY_COORDS keys)",
    )
    args = parser.parse_args()

    cities = args.cities if args.cities else sorted(CITY_COORDS.keys())

    unknown = [c for c in cities if c not in CITY_COORDS]
    if unknown:
        print(f"Unknown cities: {unknown}")
        sys.exit(1)

    if not _DB_PATH.exists():
        print(f"DB not found: {_DB_PATH}")
        sys.exit(1)

    conn = sqlite3.connect(str(_DB_PATH))
    conn.row_factory = sqlite3.Row

    print(f"Backfilling {len(cities)} cities...")
    for i, city in enumerate(cities):
        print(f"[{i+1}/{len(cities)}] {city}...")
        try:
            backfill_city(city, conn)
        except Exception as exc:
            print(f"  ERROR: {city}: {exc}")
        if i < len(cities) - 1:
            time.sleep(0.5)  # rate limit

    conn.close()
    print("Done.")


if __name__ == "__main__":
    main()
