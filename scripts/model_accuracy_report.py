#!/usr/bin/env python3
"""
Model accuracy audit — joins forecasts to settlement_cache.

Uses paper_bot.db. For each (city, target_date, model_name):
  - Takes the latest forecast by fetched_at
  - Computes MAE (mean absolute error vs actual_high_f)

Reports:
  - MAE per model
  - MAE per city (best and worst 5)
  - Worst 10 (city, model) pairs
  - Cities with MAE > 2× the global average (flag for potential exclusion)
  - Comparison to current exclusions
"""
from __future__ import annotations

import sqlite3

DB_PATH = "data/paper_bot.db"

conn = sqlite3.connect(DB_PATH)
conn.row_factory = sqlite3.Row

# --- Join: latest forecast per (city, target_date, model_name) × settlement ---
# Use a subquery to pick the most-recent fetched_at per group
rows = conn.execute("""
    SELECT f.model_name, f.city, f.target_date,
           f.predicted_high_f, s.actual_high_f,
           ABS(f.predicted_high_f - s.actual_high_f) AS abs_err
    FROM forecasts f
    INNER JOIN settlement_cache s
        ON f.city = s.city AND f.target_date = s.target_date
    WHERE f.fetched_at = (
        SELECT MAX(f2.fetched_at)
        FROM forecasts f2
        WHERE f2.city = f.city
          AND f2.target_date = f.target_date
          AND f2.model_name = f.model_name
    )
""").fetchall()

if not rows:
    print("No joined forecast+settlement rows found.")
    conn.close()
    exit(1)

# Aggregate
from collections import defaultdict

model_errors: dict[str, list[float]] = defaultdict(list)
city_errors: dict[str, list[float]] = defaultdict(list)
pair_errors: dict[tuple[str, str], list[float]] = defaultdict(list)

for r in rows:
    model_errors[r["model_name"]].append(r["abs_err"])
    city_errors[r["city"]].append(r["abs_err"])
    pair_errors[(r["city"], r["model_name"])].append(r["abs_err"])

def mae(errs: list[float]) -> float:
    return sum(errs) / len(errs) if errs else 0.0

global_mae = mae([r["abs_err"] for r in rows])

print("=" * 60)
print("MODEL ACCURACY AUDIT")
print(f"Total matched rows: {len(rows)}")
print(f"Global MAE: {global_mae:.2f}°F")
print("=" * 60)

# --- Per-model MAE ---
print("\n── MAE by Model ──")
for m, errs in sorted(model_errors.items(), key=lambda x: mae(x[1])):
    print(f"  {m:<25}  MAE={mae(errs):.2f}°F  (n={len(errs)})")

# --- Per-city MAE ---
city_mae_sorted = sorted(city_errors.items(), key=lambda x: mae(x[1]))
print("\n── MAE by City (best 5) ──")
for city, errs in city_mae_sorted[:5]:
    print(f"  {city:<6}  MAE={mae(errs):.2f}°F  (n={len(errs)})")

print("\n── MAE by City (worst 5) ──")
for city, errs in city_mae_sorted[-5:]:
    flag = "  ← FLAGGED" if mae(errs) > 2 * global_mae else ""
    print(f"  {city:<6}  MAE={mae(errs):.2f}°F  (n={len(errs)}){flag}")

# --- Worst 10 (city, model) pairs ---
pair_mae_sorted = sorted(pair_errors.items(), key=lambda x: mae(x[1]), reverse=True)[:10]
print("\n── Worst 10 (City, Model) Pairs ──")
for (city, model), errs in pair_mae_sorted:
    print(f"  {city:<6} / {model:<25}  MAE={mae(errs):.2f}°F  (n={len(errs)})")

# --- Flag cities with MAE > 2× global average ---
threshold = 2 * global_mae
flagged = [(city, mae(errs)) for city, errs in city_errors.items() if mae(errs) > threshold]
print(f"\n── Cities with MAE > 2× global avg ({threshold:.2f}°F) ──")
if flagged:
    for city, m in sorted(flagged, key=lambda x: -x[1]):
        print(f"  {city}  MAE={m:.2f}°F  ← recommend exclusion review")
else:
    print("  None — all cities within 2× global average")

# --- Compare to current exclusions ---
current_exclusions = {"SEO"}
print(f"\n── Current Exclusions: {current_exclusions} ──")
for city in current_exclusions:
    if city in city_errors:
        m = mae(city_errors[city])
        rank = sum(1 for c, e in city_errors.items() if mae(e) >= m)
        print(f"  {city}: MAE={m:.2f}°F (rank {rank}/{len(city_errors)} worst)")
    else:
        print(f"  {city}: no data")

# Suggest any new exclusions
new_flag = [c for c, m in flagged if c not in current_exclusions]
if new_flag:
    print(f"\nRecommended new exclusion reviews: {new_flag}")
else:
    print("\nNo new exclusion recommendations beyond current set.")

conn.close()
