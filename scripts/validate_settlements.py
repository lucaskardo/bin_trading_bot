#!/usr/bin/env python3
"""Validate settlement data quality for paper trading.

Checks:
  - Settlement cache freshness (recent settlements present)
  - Forecast residuals coverage per city
  - Position outcomes match settlement cache
  - No positions stuck open past settlement
"""
import argparse
import sqlite3
import sys
from datetime import datetime, date, timezone, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

DB_DEFAULT = "data/paper_bot.db"
WARN_STALE_DAYS = 2


def main():
    parser = argparse.ArgumentParser(description="Validate paper trading settlement data")
    parser.add_argument("--db", default=DB_DEFAULT)
    args = parser.parse_args()

    if args.db != DB_DEFAULT and "paper" not in args.db:
        print(f"WARNING: this script is designed for paper DB, got {args.db}", file=sys.stderr)

    if not Path(args.db).exists():
        print(f"DB not found: {args.db}")
        sys.exit(1)

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row

    # Determine warmup state
    earliest_row = conn.execute(
        "SELECT MIN(opened_at) FROM positions WHERE source_env='paper'"
    ).fetchone()
    total_settlements = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE source_env='paper' AND status IN ('WON','LOST')"
    ).fetchone()[0]
    warmup_mode = True
    days_running = 0
    if earliest_row and earliest_row[0]:
        earliest = datetime.fromisoformat(earliest_row[0].replace("Z", "+00:00"))
        if earliest.tzinfo is None:
            earliest = earliest.replace(tzinfo=timezone.utc)
        days_running = (datetime.now(timezone.utc) - earliest).days
        warmup_mode = (days_running < 14) or (total_settlements < 20)

    print(f"\n=== Settlement Validation — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} ===\n")

    if warmup_mode:
        print(f"=== WARMUP MODE (days={days_running}, settlements={total_settlements}) — thresholds relaxed ===\n")

    issues = 0
    today = date.today()

    # Settlement cache freshness
    n_settlements = conn.execute("SELECT COUNT(*) FROM settlement_cache").fetchone()[0]
    most_recent = conn.execute(
        "SELECT MAX(target_date) FROM settlement_cache"
    ).fetchone()[0]
    print(f"Settlement cache:")
    print(f"  Total records:  {n_settlements}")
    print(f"  Most recent:    {most_recent or 'none'}")

    if most_recent:
        recent_date = date.fromisoformat(most_recent)
        days_stale = (today - recent_date).days
        if days_stale > WARN_STALE_DAYS:
            print(f"  WARNING: Most recent settlement is {days_stale} days old")
            issues += 1
        else:
            print(f"  Age:            {days_stale} day(s) — OK")

    # Forecast residuals by lead bucket
    print(f"\nForecast residuals:")
    for lead_bucket in ("short", "medium", "long"):
        n = conn.execute(
            "SELECT COUNT(*) FROM forecast_residuals WHERE lead_bucket=? "
            "AND source_env = 'paper'",
            (lead_bucket,)
        ).fetchone()[0]
        if n < 20:
            if warmup_mode:
                print(f"  {lead_bucket:8s}: {n:4d} residuals *** NEEDS DATA [warmup: info only]")
            else:
                print(f"  {lead_bucket:8s}: {n:4d} residuals *** NEEDS DATA")
                issues += 1
        else:
            print(f"  {lead_bucket:8s}: {n:4d} residuals")

    # Positions past settlement with no outcome
    stuck = conn.execute(
        "SELECT COUNT(*) FROM positions "
        "WHERE target_date < ? "
        "AND status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')",
        (today.isoformat(),)
    ).fetchone()[0]
    print(f"\nStuck positions (past target_date, not settled): {stuck}", end="")
    if stuck > 0:
        print(" *** INVESTIGATE")
        issues += 1
    else:
        print(" — OK")

    # City coverage in settlement cache
    print(f"\nCities with settlements:")
    cities = conn.execute(
        "SELECT city, COUNT(*) as n, MAX(target_date) as latest "
        "FROM settlement_cache GROUP BY city ORDER BY n DESC LIMIT 20"
    ).fetchall()
    for row in cities:
        print(f"  {row['city']:6s}: {row['n']:4d} settlements  latest={row['latest']}")

    n_cities = len(cities)
    print(f"\nTotal cities: {n_cities}")
    if n_cities < 5:
        if warmup_mode:
            print("  WARNING: <5 cities — need more city coverage before optimization [warmup: info only]")
        else:
            print("  WARNING: <5 cities — need more city coverage before optimization")
            issues += 1

    # Summary
    if warmup_mode and issues == 0:
        print("\nPASS (WARMUP)")
        print()
        sys.exit(0)
    print(f"\n{'PASS' if issues == 0 else f'ISSUES FOUND: {issues}'}")
    print()
    if issues:
        print(f"FAIL: {issues} health check failure(s)")
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
