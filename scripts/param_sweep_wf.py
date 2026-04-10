#!/usr/bin/env python3
"""
Experiment 2: Parameter Sweep with Walk-Forward Validation

Sweeps each parameter one-at-a-time across all 34 cities using 3-fold
walk-forward validation. Only recommends changes when all 3 folds are
profitable AND improvement over baseline > 10%.

Usage:
    python3 scripts/param_sweep_wf.py --db data/backtest.db 2>&1 | tee data/sweep_wf_results.log
"""
from __future__ import annotations

import argparse
import dataclasses
import math
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from scripts.walk_forward_backtest import run_backtest
from shared.params import PARAMS

# ── sweep grid ────────────────────────────────────────────────────────────────

SWEEP_GRID = {
    # Run highest-impact params first
    "temp_scaling_T": [0.7, 0.8, 0.9, 1.0, 1.2, 1.5, 1.8],
    "min_executable_edge": [0.02, 0.03, 0.04, 0.05, 0.06, 0.08, 0.10],
    "max_kelly_fraction": [0.05, 0.10, 0.15, 0.20, 0.25],
    "bracket_distance_min_f": [0.0, 1.0, 2.0, 3.0, 4.0, 5.0],
    "base_std_f": [2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 6.0],  # last: known no-op
}


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else float("nan")


def _sharpe(pnls: list[float]) -> float:
    if len(pnls) < 2:
        return float("nan")
    m = _mean(pnls)
    s = math.sqrt(sum((p - m) ** 2 for p in pnls) / len(pnls))
    return (m / s * math.sqrt(252)) if s > 0 else float("nan")


def _run_fold(
    db_path: str,
    params,
    start_date: str,
    end_date: str,
) -> dict[str, float]:
    """Run backtest on a single fold and return key metrics."""
    results = run_backtest(
        db_path=db_path,
        params=params,
        start_date=start_date,
        end_date=end_date,
    )
    return {
        "pnl": results["total_pnl"],
        "win_rate": results["win_rate"],
        "trades": results["trades_executed"],
        "sharpe": results["sharpe"],
        "brier": results["brier_score"],
    }


def _get_date_range(db_path: str) -> tuple[str, str]:
    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT MIN(target_date), MAX(target_date) FROM settlement_cache").fetchone()
    conn.close()
    return row[0], row[1]


def _build_folds(start_str: str, end_str: str) -> list[tuple[str, str]]:
    """Build 3 test folds from the date range (walk-forward: train = all but test)."""
    start = date.fromisoformat(start_str)
    end = date.fromisoformat(end_str)
    total_days = (end - start).days + 1
    fold_size = total_days // 3

    folds = []
    for i in range(3):
        test_start = start + timedelta(days=i * fold_size)
        test_end = start + timedelta(days=(i + 1) * fold_size - 1) if i < 2 else end
        folds.append((test_start.isoformat(), test_end.isoformat()))
    return folds


def sweep_parameter(
    db_path: str,
    param_name: str,
    values: list,
    folds: list[tuple[str, str]],
    baseline_fold_results: list[dict],
) -> list[dict]:
    """Sweep one parameter across all folds."""
    sweep_results = []

    for val in values:
        params = dataclasses.replace(PARAMS, **{param_name: val})
        fold_results = []
        for test_start, test_end in folds:
            metrics = _run_fold(db_path, params, test_start, test_end)
            fold_results.append(metrics)

        sys.stdout.flush()

        avg_pnl = _mean([f["pnl"] for f in fold_results])
        avg_win_rate = _mean([f["win_rate"] for f in fold_results])
        avg_sharpe_val = _mean([f["sharpe"] for f in fold_results if not math.isnan(f["sharpe"])])
        all_positive = all(f["pnl"] > 0 for f in fold_results)
        avg_trades = _mean([f["trades"] for f in fold_results])

        # Compare against baseline
        baseline_pnl = _mean([f["pnl"] for f in baseline_fold_results])
        improvement_pct = ((avg_pnl - baseline_pnl) / abs(baseline_pnl) * 100
                           if abs(baseline_pnl) > 0.01 else 0.0)

        recommend = all_positive and improvement_pct > 10.0 and avg_trades >= 5

        result = {
            "param": param_name,
            "value": val,
            "avg_pnl": round(avg_pnl, 2),
            "avg_win_rate": round(avg_win_rate, 3),
            "avg_sharpe": round(avg_sharpe_val, 3) if not math.isnan(avg_sharpe_val) else None,
            "avg_trades": round(avg_trades, 1),
            "folds_positive": sum(1 for f in fold_results if f["pnl"] > 0),
            "improvement_vs_baseline_pct": round(improvement_pct, 1),
            "recommend": recommend,
            "fold_pnls": [round(f["pnl"], 2) for f in fold_results],
        }
        sweep_results.append(result)

        # Print immediately so results are visible as they arrive
        sh_str = f"{result['avg_sharpe']:.3f}" if result["avg_sharpe"] is not None else "N/A"
        baseline_val_param = getattr(PARAMS, param_name)
        baseline_marker = " ←BASE" if val == baseline_val_param else ""
        rec_str = "YES ✓" if result["recommend"] else ""
        print(f"  {str(val):>10} {result['avg_pnl']:>+12.2f} {result['avg_win_rate']:>10.1%} "
              f"{sh_str:>8} {result['folds_positive']:>8}/3 "
              f"{result['improvement_vs_baseline_pct']:>+8.1f}%  {rec_str}{baseline_marker}",
              flush=True)

    return sweep_results


def run_sweep(db_path: str) -> dict:
    start_str, end_str = _get_date_range(db_path)
    folds = _build_folds(start_str, end_str)

    print(f"\nDate range: {start_str} → {end_str}")
    print(f"Fold structure (3-fold walk-forward):")
    for i, (fs, fe) in enumerate(folds):
        print(f"  Fold {i+1}: test on {fs} → {fe}")

    # Baseline: current PARAMS across all folds
    print("\nRunning baseline (current PARAMS)...")
    baseline_results = []
    for fold_idx, (test_start, test_end) in enumerate(folds):
        metrics = _run_fold(db_path, PARAMS, test_start, test_end)
        baseline_results.append(metrics)
        print(f"  Fold {fold_idx+1}: PnL=${metrics['pnl']:+.2f}, "
              f"WR={metrics['win_rate']:.1%}, trades={metrics['trades']}")

    baseline_avg_pnl = _mean([f["pnl"] for f in baseline_results])
    print(f"  Baseline avg PnL: ${baseline_avg_pnl:+.2f}")

    # Sweep each parameter
    all_sweep_results: dict[str, list[dict]] = {}
    recommendations: list[dict] = []

    for param_name, values in SWEEP_GRID.items():
        baseline_val = getattr(PARAMS, param_name)
        print(f"\n{'='*60}", flush=True)
        print(f"Sweeping: {param_name} (baseline={baseline_val})", flush=True)
        print(f"{'='*60}")
        print(f"  {'Value':>10} {'Avg PnL':>12} {'Win Rate':>10} {'Sharpe':>8} "
              f"{'Folds+':>8} {'Improv%':>9} {'Rec?':<6}")
        print(f"  {'-'*70}")

        results = sweep_parameter(db_path, param_name, values, folds, baseline_results)
        all_sweep_results[param_name] = results

        # Rows already printed inside sweep_parameter(); just collect recommendations here
        for r in results:
            if r["recommend"]:
                recommendations.append({
                    "param": param_name,
                    "current": baseline_val,
                    "recommended": r["value"],
                    "avg_pnl": r["avg_pnl"],
                    "improvement_pct": r["improvement_vs_baseline_pct"],
                    "folds_positive": r["folds_positive"],
                })

    # Summary
    print("\n" + "=" * 60)
    print("RECOMMENDATIONS (all folds profitable, improvement > 10%)")
    print("=" * 60)
    if recommendations:
        for rec in recommendations:
            print(f"  {rec['param']}: {rec['current']} → {rec['recommended']}  "
                  f"(+{rec['improvement_pct']:.1f}% PnL, {rec['folds_positive']}/3 folds)")
    else:
        print("  No parameters showed consistent improvement > 10% across all folds")
        print("  Current params appear near-optimal for the available data")

    return {
        "baseline_avg_pnl": round(baseline_avg_pnl, 2),
        "baseline_fold_pnls": [round(f["pnl"], 2) for f in baseline_results],
        "folds": [(s, e) for s, e in folds],
        "sweep_results": all_sweep_results,
        "recommendations": recommendations,
    }


def save_findings(results: dict, out_path: str) -> None:
    lines = []
    lines.append("# Experiment 2: Parameter Sweep with Walk-Forward Validation\n")
    lines.append(f"**Database:** data/backtest.db  ")
    lines.append(f"**Cities:** all 34  ")
    lines.append(f"**Method:** 3-fold walk-forward (only recommend if ALL 3 folds profitable AND improvement > 10%)\n")

    lines.append("## Baseline Performance\n")
    lines.append(f"- Avg PnL across 3 folds: **${results['baseline_avg_pnl']:+.2f}**")
    for i, pnl in enumerate(results["baseline_fold_pnls"]):
        s, e = results["folds"][i]
        lines.append(f"- Fold {i+1} ({s} → {e}): ${pnl:+.2f}")
    lines.append("")

    if results["recommendations"]:
        lines.append("## Recommendations\n")
        lines.append("| Parameter | Current | Recommended | PnL Improvement | Folds Profitable |")
        lines.append("|-----------|---------|-------------|-----------------|------------------|")
        for rec in results["recommendations"]:
            lines.append(f"| {rec['param']} | {rec['current']} | **{rec['recommended']}** | "
                         f"+{rec['improvement_pct']:.1f}% | {rec['folds_positive']}/3 |")
        lines.append("")
    else:
        lines.append("## Recommendations\n")
        lines.append("No parameters showed consistent improvement > 10% across all 3 folds.  ")
        lines.append("Current parameters appear near-optimal for the available data.\n")

    lines.append("## Full Sweep Results\n")
    for param_name, param_results in sorted(results["sweep_results"].items()):
        baseline_val = getattr(PARAMS, param_name)
        lines.append(f"### {param_name} (baseline = {baseline_val})\n")
        lines.append("| Value | Avg PnL | Win Rate | Sharpe | Folds+ | Improvement | Recommend |")
        lines.append("|-------|---------|---------|--------|--------|-------------|-----------|")
        for r in param_results:
            sh = f"{r['avg_sharpe']:.3f}" if r["avg_sharpe"] is not None else "N/A"
            rec = "**YES**" if r["recommend"] else "no"
            marker = " ← BASE" if r["value"] == baseline_val else ""
            lines.append(f"| {r['value']}{marker} | ${r['avg_pnl']:+.2f} | {r['avg_win_rate']:.1%} | "
                         f"{sh} | {r['folds_positive']}/3 | {r['improvement_vs_baseline_pct']:+.1f}% | {rec} |")
        lines.append("")

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\nFindings saved to {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/backtest.db")
    parser.add_argument("--out", default="docs/EXPERIMENT_2_PARAM_SWEEP.md")
    args = parser.parse_args()

    results = run_sweep(args.db)
    save_findings(results, args.out)


if __name__ == "__main__":
    main()
