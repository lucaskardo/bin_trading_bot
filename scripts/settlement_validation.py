"""
Settlement Validation Script — Phase 2A

Queries settlement_cache for all settled (city, target_date) pairs and
assigns explicit trust tiers based on data source:

  EXCHANGE_VERIFIED   — Manually validated against Polymarket resolved outcomes
  INTERNALLY_VERIFIED — Station-level METAR observation (IEM ASOS or NOAA CDO)
  HIGH_RISK_UNVERIFIED — Gridded reanalysis (Open-Meteo archive) ≠ airport METAR

To achieve EXCHANGE_VERIFIED status, compare these values against Polymarket's
resolved outcome data or Weather Underground historical observations for the same
station and date.

Usage:
    python3 scripts/settlement_validation.py --db data/paper_bot.db
    python3 scripts/settlement_validation.py --db data/bot.db
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Optional


def _infer_source(source_url: Optional[str], station: Optional[str]) -> str:
    """Infer settlement data source from URL and station metadata."""
    if not source_url:
        return "unknown"
    url = str(source_url).lower()
    if "ncei.noaa.gov" in url or "www.ncdc.noaa.gov" in url:
        return "noaa_cdo"
    if "mesonet.agron.iastate.edu" in url or "asos.py" in url:
        return "iem_asos"
    if "open-meteo.com" in url or "archive-api.open-meteo" in url:
        return "openmeteo_archive"
    # Fallback: classify by station pattern (NOAA uses KLGA etc.; IEM uses same)
    return "unknown"


TRUST_TIER = {
    "noaa_cdo": "INTERNALLY_VERIFIED",
    "iem_asos": "INTERNALLY_VERIFIED",
    "openmeteo_archive": "HIGH_RISK_UNVERIFIED",
    "unknown": "HIGH_RISK_UNVERIFIED",
}


def run_validation(db_path: str) -> dict:
    """
    Run settlement validation against the given DB.

    Returns a dict with:
      rows: list of dicts (city, target_date, actual_high_f, source, station, tier)
      counts_by_tier: {tier: count}
      high_risk_cities: sorted list of cities with HIGH_RISK_UNVERIFIED data
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    try:
        rows = conn.execute(
            "SELECT city, target_date, actual_high_f, station, source_url, fetched_at "
            "FROM settlement_cache ORDER BY city, target_date"
        ).fetchall()
    except sqlite3.OperationalError as e:
        conn.close()
        raise RuntimeError(f"Could not query settlement_cache: {e}") from e

    results = []
    for row in rows:
        source = _infer_source(row["source_url"], row["station"])
        tier = TRUST_TIER.get(source, "HIGH_RISK_UNVERIFIED")
        results.append({
            "city": row["city"],
            "target_date": row["target_date"],
            "actual_high_f": row["actual_high_f"],
            "station": row["station"],
            "source": source,
            "source_url": row["source_url"],
            "tier": tier,
            "fetched_at": row["fetched_at"],
        })

    conn.close()

    counts_by_tier: dict[str, int] = {}
    for r in results:
        counts_by_tier[r["tier"]] = counts_by_tier.get(r["tier"], 0) + 1

    high_risk_cities = sorted(set(
        r["city"] for r in results if r["tier"] == "HIGH_RISK_UNVERIFIED"
    ))

    return {
        "rows": results,
        "counts_by_tier": counts_by_tier,
        "high_risk_cities": high_risk_cities,
        "total": len(results),
    }


def print_report(report: dict) -> None:
    print("\n" + "=" * 70)
    print("SETTLEMENT VALIDATION REPORT")
    print("=" * 70)
    print(f"\nTotal settled records: {report['total']}\n")

    print("By trust tier:")
    for tier, count in sorted(report["counts_by_tier"].items()):
        pct = 100.0 * count / max(report["total"], 1)
        print(f"  {tier:<30} {count:>5} ({pct:.1f}%)")

    if report["high_risk_cities"]:
        print(f"\nHIGH_RISK_UNVERIFIED cities ({len(report['high_risk_cities'])}):")
        for city in report["high_risk_cities"]:
            city_rows = [r for r in report["rows"] if r["city"] == city and
                         r["tier"] == "HIGH_RISK_UNVERIFIED"]
            print(f"  {city}: {len(city_rows)} records (gridded reanalysis — NOT airport METAR)")
    else:
        print("\nNo HIGH_RISK_UNVERIFIED entries found.")

    print("\nNOTE: To achieve EXCHANGE_VERIFIED status, compare these values")
    print("against Polymarket's resolved outcome data or Weather Underground")
    print("historical observations for the same station and date.")
    print("=" * 70 + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Settlement data trust-tier validation")
    parser.add_argument("--db", required=True, help="Path to SQLite DB file")
    parser.add_argument("--csv", help="Optional: output CSV path")
    args = parser.parse_args()

    if not Path(args.db).exists():
        print(f"ERROR: DB not found: {args.db}", file=sys.stderr)
        sys.exit(1)

    report = run_validation(args.db)
    print_report(report)

    if args.csv:
        import csv
        with open(args.csv, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=[
                "city", "target_date", "actual_high_f", "station",
                "source", "tier", "fetched_at",
            ])
            writer.writeheader()
            for r in report["rows"]:
                writer.writerow({k: r[k] for k in writer.fieldnames})
        print(f"CSV written: {args.csv}")


if __name__ == "__main__":
    main()
