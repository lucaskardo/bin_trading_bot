#!/usr/bin/env python3
"""
Experiment 5: Fair Value Calibration (Brier Score)

Generates synthetic markets at threshold offsets ±[2,4,6,8,10]°F from the
actual settlement temperature, computes fair_value for each, and measures
how well the probability estimates match outcomes.

Tests multiple base_std_f values to find the one that minimizes Brier score
globally and per-city.

Usage:
    python3 scripts/calibration_audit.py --db data/backtest.db
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.forecaster import compute_fair_value, brier_decomposition
from scripts.backfill_historical import open_backtest_db
from shared.params import PARAMS
from shared.types import ModelForecast


THRESHOLD_OFFSETS = [-10, -8, -6, -4, -2, 2, 4, 6, 8, 10]
MARKET_TYPES = ["above", "below"]
STD_VALUES_TO_TEST = [2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 6.0]


def _load_forecasts(conn: sqlite3.Connection, city: str, target_date: str) -> list[ModelForecast]:
    rows = conn.execute(
        """SELECT city, target_date, model_name, predicted_high_f, predicted_low_f,
                  confidence, ensemble_members_json, run_id, publish_time, source_url, fetched_at
           FROM forecasts
           WHERE city = ? AND target_date = ?""",
        (city, target_date),
    ).fetchall()
    result = []
    for row in rows:
        members_json = row["ensemble_members_json"]
        members = json.loads(members_json) if members_json else []
        result.append(ModelForecast(
            model_name=row["model_name"], city=row["city"],
            target_date=row["target_date"], predicted_high_f=row["predicted_high_f"],
            predicted_low_f=row["predicted_low_f"], confidence=row["confidence"],
            ensemble_members_f=members, run_id=row["run_id"] or "",
            publish_time=row["publish_time"] or "", source_url=row["source_url"] or "",
            fetched_at=row["fetched_at"] or "",
        ))
    return result


def _as_of_time(target_date: str) -> datetime:
    d = date.fromisoformat(target_date) - timedelta(days=2)
    return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=timezone.utc)


def run_calibration_audit(db_path: str) -> dict:
    conn = open_backtest_db(db_path)

    settlements = conn.execute(
        "SELECT city, target_date, actual_high_f FROM settlement_cache ORDER BY city, target_date"
    ).fetchall()

    print(f"Loaded {len(settlements):,} settlement rows")
    print(f"Generating synthetic markets at offsets: {THRESHOLD_OFFSETS}°F × 2 market types")
    print(f"Testing base_std_f values: {STD_VALUES_TO_TEST}")

    # For each std value, collect (predicted_prob, outcome) pairs
    # std → list of (prob, outcome)
    std_predictions: dict[float, list[tuple[float, float]]] = {s: [] for s in STD_VALUES_TO_TEST}
    # city × std → list of (prob, outcome)
    city_std_predictions: dict[str, dict[float, list[tuple[float, float]]]] = {}

    # Also collect for current params (which uses empirical_std_f from DB)
    current_predictions: list[tuple[float, float]] = []
    city_current_predictions: dict[str, list[tuple[float, float]]] = {}

    total_markets = 0
    skipped = 0

    for i, row in enumerate(settlements):
        city = row["city"]
        target_date = row["target_date"]
        actual_high_f = float(row["actual_high_f"])

        forecasts = _load_forecasts(conn, city, target_date)
        if not forecasts:
            skipped += 1
            continue

        as_of = _as_of_time(target_date)

        for offset in THRESHOLD_OFFSETS:
            threshold = float(round(actual_high_f + offset))
            for market_type in MARKET_TYPES:
                actual_outcome = 1.0 if (
                    (market_type == "above" and actual_high_f >= threshold) or
                    (market_type == "below" and actual_high_f < threshold)
                ) else 0.0

                # Test each std value
                for std_val in STD_VALUES_TO_TEST:
                    test_params = dataclasses.replace(PARAMS, base_std_f=std_val)
                    fv, _, _, _ = compute_fair_value(
                        forecasts=forecasts, city=city, target_date=target_date,
                        market_type=market_type, high_f=threshold, low_f=None,
                        params=test_params, conn=conn, use_mc=False,  # analytic path for speed
                        as_of_time=as_of, cutoff_date=target_date,
                    )
                    if fv is not None:
                        std_predictions[std_val].append((fv, actual_outcome))
                        city_std_predictions.setdefault(city, {}).setdefault(std_val, []).append((fv, actual_outcome))

                # Current params (empirical std from DB)
                fv_cur, _, _, _ = compute_fair_value(
                    forecasts=forecasts, city=city, target_date=target_date,
                    market_type=market_type, high_f=threshold, low_f=None,
                    params=PARAMS, conn=conn, use_mc=False,
                    as_of_time=as_of, cutoff_date=target_date,
                )
                if fv_cur is not None:
                    current_predictions.append((fv_cur, actual_outcome))
                    city_current_predictions.setdefault(city, []).append((fv_cur, actual_outcome))

                total_markets += 1

        if (i + 1) % 200 == 0:
            print(f"  Processed {i+1:,}/{len(settlements):,} settlements...", flush=True)

    conn.close()

    print(f"\nTotal synthetic markets: {total_markets:,} (skipped {skipped} with no forecasts)")

    # ── Global Brier scores by std ─────────────────────────────────────────────

    print("\n" + "=" * 60)
    print("GLOBAL BRIER SCORE BY base_std_f")
    print("=" * 60)
    print(f"{'base_std_f':>12} {'N':>8} {'Brier':>10} {'Reliability':>14} {'Resolution':>12}")
    print("-" * 60)

    std_brier_results: dict[float, dict] = {}
    for std_val in STD_VALUES_TO_TEST:
        pairs = std_predictions[std_val]
        if not pairs:
            continue
        preds, outcomes = zip(*pairs)
        decomp = brier_decomposition(list(preds), list(outcomes))
        std_brier_results[std_val] = {
            "n": len(pairs),
            "brier": round(decomp["brier"], 4),
            "reliability": round(decomp["reliability"], 4),
            "resolution": round(decomp["resolution"], 4),
            "brier_index": round(decomp["brier_index"], 1),
        }
        print(f"  {std_val:>10.1f} {len(pairs):>8,} {decomp['brier']:>10.4f} "
              f"{decomp['reliability']:>14.4f} {decomp['resolution']:>12.4f}")

    # Current params result
    if current_predictions:
        preds, outcomes = zip(*current_predictions)
        decomp_cur = brier_decomposition(list(preds), list(outcomes))
        cur_brier = decomp_cur["brier"]
        print(f"\n  Current params (empirical std): Brier = {cur_brier:.4f}  "
              f"(Reliability: {decomp_cur['reliability']:.4f}, "
              f"Resolution: {decomp_cur['resolution']:.4f})")

    best_std = min(std_brier_results, key=lambda s: std_brier_results[s]["brier"])
    best_brier = std_brier_results[best_std]["brier"]
    print(f"\n  Optimal global base_std_f: {best_std}  (Brier = {best_brier:.4f})")
    current_brier_at_4 = std_brier_results.get(4.0, {}).get("brier", float("nan"))
    if not math.isnan(current_brier_at_4):
        improvement = (current_brier_at_4 - best_brier) / current_brier_at_4 * 100
        print(f"  Improvement over base_std_f=4.0: {improvement:.1f}%")

    # ── Per-city optimal std ───────────────────────────────────────────────────

    print("\n" + "=" * 70)
    print("PER-CITY OPTIMAL base_std_f")
    print("=" * 70)
    print(f"{'City':<6} {'Opt Std':>10} {'Brier@opt':>12} {'Brier@4.0':>12} {'Improvement':>13}")
    print("-" * 55)

    city_optimal_std: dict[str, float] = {}
    city_brier_results: dict[str, dict] = {}

    for city in sorted(city_std_predictions.keys()):
        city_briers = {}
        for std_val in STD_VALUES_TO_TEST:
            pairs = city_std_predictions[city].get(std_val, [])
            if len(pairs) < 10:
                continue
            preds, outcomes = zip(*pairs)
            decomp = brier_decomposition(list(preds), list(outcomes))
            city_briers[std_val] = decomp["brier"]

        if not city_briers:
            continue

        opt_std = min(city_briers, key=lambda s: city_briers[s])
        opt_brier = city_briers[opt_std]
        brier_at_4 = city_briers.get(4.0, float("nan"))

        city_optimal_std[city] = opt_std
        city_brier_results[city] = {"opt_std": opt_std, "opt_brier": round(opt_brier, 4),
                                     "brier_at_4": round(brier_at_4, 4) if not math.isnan(brier_at_4) else None}

        if not math.isnan(brier_at_4) and brier_at_4 > 0:
            improv = (brier_at_4 - opt_brier) / brier_at_4 * 100
            print(f"  {city:<4} {opt_std:>10.1f} {opt_brier:>12.4f} {brier_at_4:>12.4f} {improv:>12.1f}%")
        else:
            print(f"  {city:<4} {opt_std:>10.1f} {opt_brier:>12.4f} {'N/A':>12}")

    # ── Reliability diagram (global, current params) ───────────────────────────

    if current_predictions:
        print("\n" + "=" * 60)
        print("RELIABILITY DIAGRAM (current params, 10 probability buckets)")
        print("=" * 60)
        print(f"{'Bucket':<15} {'N':>6} {'Mean Pred':>12} {'Actual Freq':>13} {'Deviation':>11}")
        print("-" * 60)

        n_bins = 10
        all_preds, all_outcomes = zip(*current_predictions)
        bin_data = []
        for b in range(n_bins):
            lo = b / n_bins
            hi = (b + 1) / n_bins
            indices = [i for i, p in enumerate(all_preds)
                       if (lo <= p < hi) or (b == n_bins - 1 and p == hi)]
            if not indices:
                continue
            mean_pred = sum(all_preds[i] for i in indices) / len(indices)
            actual_freq = sum(all_outcomes[i] for i in indices) / len(indices)
            dev = mean_pred - actual_freq
            bin_data.append({
                "bucket": f"{lo:.1f}-{hi:.1f}",
                "n": len(indices),
                "mean_pred": round(mean_pred, 3),
                "actual_freq": round(actual_freq, 3),
                "deviation": round(dev, 3),
            })
            print(f"  {f'{lo:.1f}–{hi:.1f}':<13} {len(indices):>6} {mean_pred:>12.3f} "
                  f"{actual_freq:>13.3f} {dev:>+11.3f}")

    # ── Per-city calibration at current params ────────────────────────────────

    print("\n" + "=" * 60)
    print("PER-CITY BRIER (current params)")
    print("=" * 60)
    print(f"{'City':<6} {'N':>6} {'Brier':>10} {'Quality':<15}")
    print("-" * 40)

    city_current_briers: dict[str, float] = {}
    for city in sorted(city_current_predictions.keys()):
        pairs = city_current_predictions[city]
        if not pairs:
            continue
        preds, outcomes = zip(*pairs)
        decomp = brier_decomposition(list(preds), list(outcomes))
        b = decomp["brier"]
        city_current_briers[city] = round(b, 4)
        quality = "excellent (<0.10)" if b < 0.10 else ("good (0.10–0.15)" if b < 0.15 else ("fair (0.15–0.20)" if b < 0.20 else "poor (>0.20)"))
        print(f"  {city:<4} {len(pairs):>6} {b:>10.4f}  {quality}")

    return {
        "std_brier_results": std_brier_results,
        "best_global_std": best_std,
        "best_global_brier": round(best_brier, 4),
        "current_brier": round(cur_brier, 4) if current_predictions else None,
        "city_optimal_std": city_optimal_std,
        "city_brier_results": city_brier_results,
        "city_current_briers": city_current_briers,
    }


def save_findings(results: dict, out_path: str) -> None:
    lines = []
    lines.append("# Experiment 5: Fair Value Calibration (Brier Score)\n")
    lines.append(f"**Database:** data/backtest.db  ")
    lines.append(f"**Markets evaluated:** synthetic at ±[2,4,6,8,10]°F offsets  \n")

    lines.append("## Key Finding\n")
    cur_b = results.get("current_brier")
    best_b = results["best_global_brier"]
    best_s = results["best_global_std"]
    lines.append(f"- Optimal global `base_std_f`: **{best_s}** (Brier = {best_b:.4f})")
    if cur_b:
        quality = "excellent" if cur_b < 0.10 else ("good" if cur_b < 0.15 else ("fair" if cur_b < 0.20 else "poor"))
        lines.append(f"- Current params (empirical std): Brier = **{cur_b:.4f}** ({quality})")
    lines.append("")

    lines.append("## Global Brier Score by base_std_f\n")
    lines.append("| base_std_f | N | Brier | Reliability | Resolution |")
    lines.append("|------------|---|-------|-------------|------------|")
    for std_val, s in sorted(results["std_brier_results"].items()):
        marker = " ← BEST" if std_val == best_s else ""
        lines.append(f"| {std_val} | {s['n']:,} | {s['brier']:.4f} | "
                     f"{s['reliability']:.4f} | {s['resolution']:.4f} |{marker}")

    lines.append("\n## Per-City Optimal base_std_f\n")
    lines.append("| City | Optimal Std | Brier@opt | Brier@4.0 | Improvement |")
    lines.append("|------|------------|-----------|-----------|-------------|")
    for city, s in sorted(results["city_brier_results"].items()):
        b4 = s.get("brier_at_4")
        if b4 and b4 > 0:
            improv = (b4 - s["opt_brier"]) / b4 * 100
            lines.append(f"| {city} | {s['opt_std']} | {s['opt_brier']:.4f} | "
                         f"{b4:.4f} | {improv:.1f}% |")
        else:
            lines.append(f"| {city} | {s['opt_std']} | {s['opt_brier']:.4f} | N/A | N/A |")

    lines.append("\n## Per-City Brier (current params)\n")
    lines.append("| City | N | Brier | Quality |")
    lines.append("|------|---|-------|---------|")
    for city, b in sorted(results["city_current_briers"].items()):
        quality = "excellent" if b < 0.10 else ("good" if b < 0.15 else ("fair" if b < 0.20 else "poor"))
        lines.append(f"| {city} | — | {b:.4f} | {quality} |")

    lines.append("\n## Calibration Interpretation\n")
    lines.append("- Brier < 0.10: Excellent — probabilities well-matched to reality")
    lines.append("- Brier 0.10–0.15: Good — minor miscalibration")
    lines.append("- Brier 0.15–0.20: Fair — needs recalibration")
    lines.append("- Brier > 0.20: Poor — significant miscalibration (random = 0.25)")
    lines.append("")
    lines.append(f"**Recommendation:** Use `base_std_f = {best_s}` globally. "
                 f"Per-city values from Experiment 3 will further improve calibration.")

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\nFindings saved to {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/backtest.db")
    parser.add_argument("--out", default="docs/EXPERIMENT_5_CALIBRATION.md")
    args = parser.parse_args()

    results = run_calibration_audit(args.db)
    save_findings(results, args.out)


if __name__ == "__main__":
    main()
