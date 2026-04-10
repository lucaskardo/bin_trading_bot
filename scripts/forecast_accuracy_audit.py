#!/usr/bin/env python3
"""
Experiment 3: Forecast Accuracy Audit

Joins every forecast in backtest.db to the actual settlement temperature and
computes per-model, per-city, seasonal, and temperature-regime error statistics.

The empirical std-dev of forecast errors IS what base_std_f should be.

Usage:
    python3 scripts/forecast_accuracy_audit.py --db data/backtest.db
"""
from __future__ import annotations

import argparse
import math
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


# ── helpers ───────────────────────────────────────────────────────────────────

def _open(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else float("nan")


def _std(xs: list[float]) -> float:
    if len(xs) < 2:
        return float("nan")
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))


def _mae(errors: list[float]) -> float:
    return _mean([abs(e) for e in errors])


def _rmse(errors: list[float]) -> float:
    if not errors:
        return float("nan")
    return math.sqrt(sum(e ** 2 for e in errors) / len(errors))


def _season(month: int) -> str:
    if month in (12, 1, 2):
        return "DJF"
    if month in (3, 4, 5):
        return "MAM"
    if month in (6, 7, 8):
        return "JJA"
    return "SON"


def _temp_regime(actual_f: float) -> str:
    if actual_f < 40:
        return "cold (<40°F)"
    if actual_f < 60:
        return "cool (40–60°F)"
    if actual_f < 80:
        return "moderate (60–80°F)"
    return "hot (>80°F)"


# ── main audit ────────────────────────────────────────────────────────────────

def run_audit(db_path: str) -> dict:
    conn = _open(db_path)

    rows = conn.execute(
        """
        SELECT f.city, f.target_date, f.model_name,
               f.predicted_high_f, s.actual_high_f
        FROM forecasts f
        JOIN settlement_cache s
          ON s.city = f.city AND s.target_date = f.target_date
        WHERE f.predicted_high_f IS NOT NULL
          AND s.actual_high_f IS NOT NULL
        ORDER BY f.city, f.target_date, f.model_name
        """
    ).fetchall()
    conn.close()

    if not rows:
        print("ERROR: No matching rows between forecasts and settlement_cache")
        sys.exit(1)

    print(f"Loaded {len(rows):,} (city, date, model) forecast/settlement pairs")

    # ── bucket data ───────────────────────────────────────────────────────────

    # by_model[model] = list of signed errors
    by_model: dict[str, list[float]] = {}
    # by_city[city] = list of signed errors (across all models)
    by_city: dict[str, list[float]] = {}
    # by_city_model[city][model] = list of signed errors
    by_city_model: dict[str, dict[str, list[float]]] = {}
    # by_season[season] = list of errors
    by_season: dict[str, list[float]] = {}
    # by_regime[regime] = list of errors
    by_regime: dict[str, list[float]] = {}
    # city_model_per_season[city][model][season] = list of errors
    city_model_per_season: dict[str, dict[str, dict[str, list[float]]]] = {}

    for row in rows:
        city: str = row["city"]
        model: str = row["model_name"]
        pred: float = float(row["predicted_high_f"])
        actual: float = float(row["actual_high_f"])
        err: float = pred - actual

        month = int(row["target_date"][5:7])
        season = _season(month)
        regime = _temp_regime(actual)

        by_model.setdefault(model, []).append(err)
        by_city.setdefault(city, []).append(err)
        by_city_model.setdefault(city, {}).setdefault(model, []).append(err)
        by_season.setdefault(season, []).append(err)
        by_regime.setdefault(regime, []).append(err)
        city_model_per_season.setdefault(city, {}).setdefault(model, {}).setdefault(season, []).append(err)

    # ── model summary ─────────────────────────────────────────────────────────

    print("\n" + "=" * 70)
    print("MODEL ACCURACY SUMMARY")
    print("=" * 70)
    print(f"{'Model':<22} {'N':>6} {'Mean Err':>10} {'MAE':>8} {'RMSE':>8} {'Std':>8}")
    print("-" * 70)

    model_stats: dict[str, dict] = {}
    for model, errs in sorted(by_model.items()):
        stats = {
            "n": len(errs),
            "mean_bias": round(_mean(errs), 3),
            "mae": round(_mae(errs), 3),
            "rmse": round(_rmse(errs), 3),
            "std": round(_std(errs), 3),
        }
        model_stats[model] = stats
        print(f"  {model:<20} {stats['n']:>6,} {stats['mean_bias']:>+10.3f} "
              f"{stats['mae']:>8.3f} {stats['rmse']:>8.3f} {stats['std']:>8.3f}")

    # ── city summary ──────────────────────────────────────────────────────────

    print("\n" + "=" * 70)
    print("PER-CITY ACCURACY (both models combined)")
    print("=" * 70)
    print(f"{'City':<6} {'N':>5} {'Mean Bias':>10} {'MAE':>8} {'RMSE':>8} {'Std':>8} {'Flag':<12}")
    print("-" * 70)

    city_stats: dict[str, dict] = {}
    for city, errs in sorted(by_city.items()):
        mae = _mae(errs)
        std = _std(errs)
        flag = ""
        if mae > 6.0:
            flag = "EXCLUDE"
        elif mae > 4.0:
            flag = "WARN"
        stats = {
            "n": len(errs),
            "mean_bias": round(_mean(errs), 3),
            "mae": round(mae, 3),
            "rmse": round(_rmse(errs), 3),
            "std": round(std, 3),
            "recommended_base_std_f": round(max(1.5, std), 2),
            "flag": flag,
        }
        city_stats[city] = stats
        print(f"  {city:<4} {stats['n']:>5,} {stats['mean_bias']:>+10.3f} "
              f"{stats['mae']:>8.3f} {stats['rmse']:>8.3f} {stats['std']:>8.3f}  {flag}")

    # ── seasonal breakdown ────────────────────────────────────────────────────

    print("\n" + "=" * 70)
    print("SEASONAL ACCURACY")
    print("=" * 70)
    print(f"{'Season':<8} {'N':>6} {'Mean Bias':>10} {'MAE':>8} {'RMSE':>8}")
    print("-" * 70)

    season_stats: dict[str, dict] = {}
    for season in ["DJF", "MAM", "JJA", "SON"]:
        errs = by_season.get(season, [])
        if not errs:
            continue
        s = {
            "n": len(errs),
            "mean_bias": round(_mean(errs), 3),
            "mae": round(_mae(errs), 3),
            "rmse": round(_rmse(errs), 3),
        }
        season_stats[season] = s
        print(f"  {season:<6} {s['n']:>6,} {s['mean_bias']:>+10.3f} {s['mae']:>8.3f} {s['rmse']:>8.3f}")

    # ── temperature regime breakdown ──────────────────────────────────────────

    print("\n" + "=" * 70)
    print("TEMPERATURE REGIME ACCURACY")
    print("=" * 70)
    print(f"{'Regime':<25} {'N':>6} {'Mean Bias':>10} {'MAE':>8} {'RMSE':>8}")
    print("-" * 70)

    regime_stats: dict[str, dict] = {}
    for regime, errs in sorted(by_regime.items()):
        s = {
            "n": len(errs),
            "mean_bias": round(_mean(errs), 3),
            "mae": round(_mae(errs), 3),
            "rmse": round(_rmse(errs), 3),
        }
        regime_stats[regime] = s
        print(f"  {regime:<23} {s['n']:>6,} {s['mean_bias']:>+10.3f} {s['mae']:>8.3f} {s['rmse']:>8.3f}")

    # ── city × model interaction ──────────────────────────────────────────────

    print("\n" + "=" * 70)
    print("CITY × MODEL INTERACTION (MAE)")
    print("=" * 70)

    models_sorted = sorted(by_model.keys())
    header = f"  {'City':<6}" + "".join(f"{m.replace('_seamless',''):>12}" for m in models_sorted) + f"  {'Difference':>12}"
    print(header)
    print("-" * 70)

    city_model_stats: dict[str, dict] = {}
    for city in sorted(by_city_model.keys()):
        maes = {}
        for model in models_sorted:
            errs = by_city_model[city].get(model, [])
            maes[model] = round(_mae(errs), 3) if errs else float("nan")
        city_model_stats[city] = maes
        vals = [maes.get(m, float("nan")) for m in models_sorted]
        diff_str = ""
        if len(vals) == 2 and not any(math.isnan(v) for v in vals):
            diff = vals[0] - vals[1]
            diff_str = f"{diff:+.3f}"
        row_str = f"  {city:<6}" + "".join(f"{v:>12.3f}" if not math.isnan(v) else f"{'N/A':>12}" for v in vals)
        print(row_str + f"  {diff_str:>12}")

    # ── recommended per-city base_std_f ──────────────────────────────────────

    print("\n" + "=" * 70)
    print("RECOMMENDED PER-CITY base_std_f (empirical std of forecast errors)")
    print(f"Current global value: base_std_f = 4.0")
    print("=" * 70)

    # Global empirical std
    all_errors = [err for errs in by_city.values() for err in errs]
    global_std = _std(all_errors)
    global_mae = _mae(all_errors)
    print(f"Global empirical std: {global_std:.3f}°F  (MAE: {global_mae:.3f}°F)")

    recommend: dict[str, float] = {}
    warns: list[str] = []
    excludes: list[str] = []

    for city, s in sorted(city_stats.items()):
        rec = s["recommended_base_std_f"]
        recommend[city] = rec
        if s["flag"] == "EXCLUDE":
            excludes.append(city)
        elif s["flag"] == "WARN":
            warns.append(city)

    print(f"\nPer-city recommendations (sorted by std desc):")
    print(f"  {'City':<6} {'Std':>8} {'Recommended':>12} {'vs 4.0':>10} {'Flag':<10}")
    print("-" * 50)
    for city, s in sorted(city_stats.items(), key=lambda x: -x[1]["std"]):
        delta = s["recommended_base_std_f"] - 4.0
        print(f"  {city:<6} {s['std']:>8.3f} {s['recommended_base_std_f']:>12.2f} "
              f"{delta:>+10.2f}  {s['flag']}")

    if warns:
        print(f"\nWARN cities (MAE > 4°F): {', '.join(warns)}")
    if excludes:
        print(f"EXCLUDE candidates (MAE > 6°F): {', '.join(excludes)}")

    return {
        "model_stats": model_stats,
        "city_stats": city_stats,
        "season_stats": season_stats,
        "regime_stats": regime_stats,
        "city_model_stats": city_model_stats,
        "global_std": round(global_std, 3),
        "global_mae": round(global_mae, 3),
        "recommend_base_std_f": recommend,
        "warn_cities": warns,
        "exclude_cities": excludes,
    }


def save_findings(results: dict, out_path: str) -> None:
    lines = []
    lines.append("# Experiment 3: Forecast Accuracy Audit\n")
    lines.append(f"**Database:** data/backtest.db  ")
    lines.append(f"**Coverage:** 34 cities × 90 days (Dec 29, 2025 – Mar 28, 2026)  ")
    lines.append(f"**Models:** gfs_seamless, icon_seamless  \n")

    lines.append("## Key Finding\n")
    lines.append(f"Global empirical forecast std: **{results['global_std']:.3f}°F** "
                 f"(MAE: {results['global_mae']:.3f}°F)  ")
    lines.append(f"Current `base_std_f = 4.0` — {'SLIGHTLY HIGH' if results['global_std'] < 3.5 else 'APPROPRIATE' if results['global_std'] < 4.5 else 'TOO LOW'}\n")

    lines.append("## Model Accuracy\n")
    lines.append("| Model | N | Mean Bias | MAE | RMSE | Std |")
    lines.append("|-------|---|-----------|-----|------|-----|")
    for model, s in sorted(results["model_stats"].items()):
        lines.append(f"| {model} | {s['n']:,} | {s['mean_bias']:+.3f}°F | "
                     f"{s['mae']:.3f}°F | {s['rmse']:.3f}°F | {s['std']:.3f}°F |")

    lines.append("\n## Per-City Accuracy\n")
    lines.append("| City | N | Mean Bias | MAE | RMSE | Std | Rec. base_std_f | Flag |")
    lines.append("|------|---|-----------|-----|------|-----|-----------------|------|")
    for city, s in sorted(results["city_stats"].items()):
        lines.append(f"| {city} | {s['n']} | {s['mean_bias']:+.3f}°F | "
                     f"{s['mae']:.3f}°F | {s['rmse']:.3f}°F | {s['std']:.3f}°F | "
                     f"**{s['recommended_base_std_f']:.2f}** | {s['flag']} |")

    lines.append("\n## Seasonal Accuracy\n")
    lines.append("| Season | N | Mean Bias | MAE | RMSE |")
    lines.append("|--------|---|-----------|-----|------|")
    for season, s in sorted(results["season_stats"].items()):
        lines.append(f"| {season} | {s['n']:,} | {s['mean_bias']:+.3f}°F | "
                     f"{s['mae']:.3f}°F | {s['rmse']:.3f}°F |")

    lines.append("\n## Temperature Regime Accuracy\n")
    lines.append("| Regime | N | Mean Bias | MAE | RMSE |")
    lines.append("|--------|---|-----------|-----|------|")
    for regime, s in sorted(results["regime_stats"].items()):
        lines.append(f"| {regime} | {s['n']:,} | {s['mean_bias']:+.3f}°F | "
                     f"{s['mae']:.3f}°F | {s['rmse']:.3f}°F |")

    lines.append("\n## Recommended Per-City base_std_f\n")
    lines.append("```python")
    lines.append("CITY_BASE_STD_F = {")
    for city, v in sorted(results["recommend_base_std_f"].items()):
        lines.append(f'    "{city}": {v:.2f},')
    lines.append("}")
    lines.append("```\n")

    if results["warn_cities"]:
        lines.append(f"**WARN** (MAE > 4°F): {', '.join(results['warn_cities'])}\n")
    if results["exclude_cities"]:
        lines.append(f"**EXCLUDE** (MAE > 6°F): {', '.join(results['exclude_cities'])}\n")

    lines.append("\n## Actionable Recommendations\n")
    too_low = [c for c, v in results["recommend_base_std_f"].items() if v < 3.5]
    too_high = [c for c, v in results["recommend_base_std_f"].items() if v > 5.0]
    ok = [c for c, v in results["recommend_base_std_f"].items() if 3.5 <= v <= 5.0]
    lines.append(f"- Cities where 4.0 is TOO HIGH (>4.0 but empirical < 3.5, so model over-estimates uncertainty): {', '.join(too_low) or 'none'}")
    lines.append(f"- Cities where 4.0 is TOO LOW (empirical > 5.0): {', '.join(too_high) or 'none'}")
    lines.append(f"- Cities where 4.0 is approximately correct (3.5–5.0): {len(ok)} cities")
    lines.append(f"\nThe single highest-impact change: replace global `base_std_f=4.0` with "
                 f"per-city values via `CITY_BASE_STD_F` lookup in `empirical_std_f()`.")

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\nFindings saved to {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/backtest.db")
    parser.add_argument("--out", default="docs/EXPERIMENT_3_FORECAST_ACCURACY.md")
    args = parser.parse_args()

    results = run_audit(args.db)
    save_findings(results, args.out)


if __name__ == "__main__":
    main()
