#!/usr/bin/env python3
"""
Conformal vs heuristic width comparison.

Reads forecast_residuals from paper_bot.db and compares:
  - Conformal width (90th-pct quantile / 1.96)
  - Heuristic width (PARAMS.base_std_f = 4.0°F)

Reports empirical 90% coverage at each aggregation level.
NOTE: backfilled forecasts all have lead_bucket='long' (48h simulated lead).
      'short' and 'medium' buckets only contain paper/live data — sparse.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from shared.params import PARAMS

DB_PATH = "data/paper_bot.db"
ALPHA = 0.10
MIN_RESIDUALS = 15
HEURISTIC_STD = PARAMS.base_std_f  # 4.0°F


def conformal_std(values: list[float]) -> float:
    """90th-pct quantile / 1.96 (matches ConformalPredictor)."""
    n = len(values)
    idx = min(int(n * (1 - ALPHA)), n - 1)
    return sorted(values)[idx] / 1.96


def empirical_coverage(residuals: list[float], std: float) -> float:
    """% of abs_residuals ≤ std * 1.96 (i.e., within the prediction interval)."""
    threshold = std * 1.96
    return sum(1 for r in residuals if r <= threshold) / len(residuals)


conn = sqlite3.connect(DB_PATH)
conn.row_factory = sqlite3.Row

# --- Lead bucket distribution ---
print("=" * 60)
print("FORECAST RESIDUALS — LEAD BUCKET DISTRIBUTION")
print("=" * 60)
buckets = conn.execute(
    "SELECT lead_bucket, COUNT(*) as n FROM forecast_residuals GROUP BY lead_bucket ORDER BY n DESC"
).fetchall()
total_resid = sum(r["n"] for r in buckets)
for b in buckets:
    print(f"  {b['lead_bucket']:<10} {b['n']:>5} ({b['n']/total_resid*100:.0f}%)")
print(f"  TOTAL     {total_resid:>5}")
print()
print("NOTE: 'long' is entirely from backfilled data (48h simulated lead).")
print("      'short'/'medium' = paper/live data only — very sparse.")
print()

# --- Per (city, season, lead_bucket) groups with >= MIN_RESIDUALS ---
print("=" * 60)
print(f"PER-BUCKET COMPARISON (groups with >= {MIN_RESIDUALS} residuals)")
print("=" * 60)
print(f"{'Group':<35} {'N':>5}  {'Conf-std':>9}  {'Heur-std':>9}  {'Conf-cov':>9}  {'Heur-cov':>9}")
print("-" * 80)

groups = conn.execute(
    """SELECT city, season, lead_bucket, COUNT(*) as n
       FROM forecast_residuals
       GROUP BY city, season, lead_bucket
       HAVING n >= ?
       ORDER BY n DESC""",
    (MIN_RESIDUALS,),
).fetchall()

bucket_conf_covs: dict[str, list[float]] = {}
bucket_heur_covs: dict[str, list[float]] = {}

for g in groups:
    rows = conn.execute(
        """SELECT abs_residual_f, predicted_f, actual_f
           FROM forecast_residuals
           WHERE city=? AND season=? AND lead_bucket=?""",
        (g["city"], g["season"], g["lead_bucket"]),
    ).fetchall()
    abs_resids = [r["abs_residual_f"] for r in rows]

    conf_s = conformal_std(abs_resids)
    heur_s = HEURISTIC_STD
    conf_cov = empirical_coverage(abs_resids, conf_s)
    heur_cov = empirical_coverage(abs_resids, heur_s)

    label = f"{g['city']}/{g['season']}/{g['lead_bucket']}"
    print(f"  {label:<33} {g['n']:>5}  {conf_s:>9.2f}  {heur_s:>9.2f}  {conf_cov:>8.1%}  {heur_cov:>8.1%}")

    bkt = g["lead_bucket"]
    bucket_conf_covs.setdefault(bkt, []).append(conf_cov)
    bucket_heur_covs.setdefault(bkt, []).append(heur_cov)

# --- City-level aggregation ---
print()
print("=" * 60)
print("CITY-LEVEL AGGREGATION (all seasons/buckets combined)")
print("=" * 60)
print(f"{'City':<10} {'N':>5}  {'Conf-std':>9}  {'Heur-std':>9}  {'Conf-cov':>9}  {'Heur-cov':>9}")
print("-" * 65)

city_rows = conn.execute(
    """SELECT city, COUNT(*) as n FROM forecast_residuals GROUP BY city HAVING n >= ? ORDER BY n DESC""",
    (MIN_RESIDUALS,),
).fetchall()

city_conf_covs = []
city_heur_covs = []

for cr in city_rows:
    rows = conn.execute(
        "SELECT abs_residual_f FROM forecast_residuals WHERE city=?", (cr["city"],)
    ).fetchall()
    abs_resids = [r["abs_residual_f"] for r in rows]

    conf_s = conformal_std(abs_resids)
    heur_s = HEURISTIC_STD
    conf_cov = empirical_coverage(abs_resids, conf_s)
    heur_cov = empirical_coverage(abs_resids, heur_s)

    print(f"  {cr['city']:<8} {cr['n']:>5}  {conf_s:>9.2f}  {heur_s:>9.2f}  {conf_cov:>8.1%}  {heur_cov:>8.1%}")
    city_conf_covs.append(conf_cov)
    city_heur_covs.append(heur_cov)

# --- Global aggregation ---
print()
print("=" * 60)
print("GLOBAL AGGREGATION")
print("=" * 60)
all_rows = conn.execute("SELECT abs_residual_f FROM forecast_residuals").fetchall()
all_resids = [r["abs_residual_f"] for r in all_rows]

if len(all_resids) >= MIN_RESIDUALS:
    global_conf_s = conformal_std(all_resids)
    global_heur_s = HEURISTIC_STD
    global_conf_cov = empirical_coverage(all_resids, global_conf_s)
    global_heur_cov = empirical_coverage(all_resids, global_heur_s)

    print(f"  N={len(all_resids)}")
    print(f"  Conformal std:   {global_conf_s:.2f}°F  → coverage: {global_conf_cov:.1%}")
    print(f"  Heuristic std:   {global_heur_s:.2f}°F  → coverage: {global_heur_cov:.1%}")
    print(f"  Target coverage: {(1-ALPHA):.0%} (alpha={ALPHA})")

    wider = "conformal" if global_conf_s > global_heur_s else "heuristic"
    print(f"  {wider.upper()} is wider globally")
    if global_conf_cov >= (1 - ALPHA) - 0.05:
        print("  Conformal coverage is within 5pp of target — calibration OK")
    else:
        print(f"  WARNING: Conformal coverage {global_conf_cov:.1%} is below target {1-ALPHA:.0%}")

print()
print("NOTE: use_conformal_overlay remains False — not enabling without more paper/live data.")
conn.close()
