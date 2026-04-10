#!/usr/bin/env python3
"""
Backfill last 45 days of settlement data into paper_bot.db.

Iterates every city in CORE_CITIES × last 45 calendar days,
calls fetch_settlement(), and INSERTs into settlement_cache.
Rate-limited to 0.5s per call. Skips today (no settlement yet).
"""
from __future__ import annotations

import sqlite3
import time
from datetime import date, timedelta, timezone, datetime

from clients.nws_settlement import fetch_settlement, SettlementError
from strategies.value_entry import CORE_CITIES

DB_PATH = "data/paper_bot.db"
DAYS_BACK = 45

conn = sqlite3.connect(DB_PATH)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA busy_timeout=60000")

today = date.today()
dates = [
    (today - timedelta(days=d)).isoformat()
    for d in range(1, DAYS_BACK + 1)  # exclude today (no settlement yet)
]
cities = sorted(CORE_CITIES)

total_inserted = 0
total_skipped = 0
pair_count = 0
total_pairs = len(cities) * len(dates)

print(f"Backfilling {len(cities)} cities × {len(dates)} dates = {total_pairs} pairs")

for city in cities:
    for target_date in dates:
        pair_count += 1
        try:
            result = fetch_settlement(city, target_date)
            conn.execute(
                """INSERT OR IGNORE INTO settlement_cache
                   (city, target_date, actual_high_f, station, source_url, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    city,
                    target_date,
                    result["actual_high_f"],
                    result["station"],
                    result.get("source_url", ""),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            if conn.execute("SELECT changes()").fetchone()[0] > 0:
                total_inserted += 1
            else:
                total_skipped += 1
        except (SettlementError, KeyError, Exception) as exc:
            total_skipped += 1

        if total_inserted % 100 == 0 and total_inserted > 0 and conn.in_transaction:
            conn.commit()

        if pair_count % 50 == 0:
            print(f"  Progress: {pair_count}/{total_pairs}  inserted={total_inserted}  skipped={total_skipped}")

        time.sleep(0.5)

conn.commit()

final = conn.execute("SELECT COUNT(*) FROM settlement_cache").fetchone()[0]
print(f"\nDone. Total rows inserted this run: {total_inserted}")
print(f"Total rows in settlement_cache: {final}")
conn.close()
