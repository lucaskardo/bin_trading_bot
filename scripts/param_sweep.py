#!/usr/bin/env python3
"""
Sweep key parameters of the trading pipeline and rank by PnL impact.

For each parameter, runs the backtest across all configured values, prints a
comparison table with the current value marked, then ranks all parameters by
their PnL range after sweeping.

Results saved to data/sweep_results.json and data/optimized_params.json.

Usage:
    python3 scripts/param_sweep.py --db data/backtest.db                    # full sweep
    python3 scripts/param_sweep.py --db data/backtest.db --param base_std_f # single param
    python3 scripts/param_sweep.py --db data/backtest.db --quick            # fewer values
    python3 scripts/param_sweep.py --db data/backtest.db --param base_std_f --cities NYC --days 7
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from scripts.backfill_historical import open_backtest_db
from scripts.walk_forward_backtest import run_backtest
from shared.params import PARAMS

# Full sweep grid
SWEEPS: dict[str, list[float]] = {
    "base_std_f": [3.0, 3.5, 4.0, 4.5, 5.0, 5.5, 6.0, 7.0, 8.0],
    "temp_scaling_T": [0.5, 0.75, 1.0, 1.25, 1.5, 2.0],
    "min_executable_edge": [0.04, 0.06, 0.08, 0.10, 0.12, 0.15],
    "bracket_distance_min_f": [2.0, 3.0, 4.0, 5.0, 6.0, 8.0],
    "max_kelly_fraction": [0.02, 0.03, 0.05, 0.08, 0.10],
    "convergence_exit_threshold": [0.02, 0.03, 0.04, 0.05],
    "reversal_exit_threshold": [0.08, 0.10, 0.12, 0.15],
}

# Reduced grid for --quick mode
SWEEPS_QUICK: dict[str, list[float]] = {
    "base_std_f": [3.0, 4.0, 5.0, 7.0],
    "temp_scaling_T": [0.5, 1.0, 1.5, 2.0],
    "min_executable_edge": [0.04, 0.08, 0.12, 0.15],
    "bracket_distance_min_f": [2.0, 4.0, 6.0, 8.0],
    "max_kelly_fraction": [0.02, 0.05, 0.10],
    "convergence_exit_threshold": [0.02, 0.04],
    "reversal_exit_threshold": [0.08, 0.12, 0.15],
}


def _get_current_value(param_name: str) -> float:
    """Return the current PARAMS value for a parameter."""
    return float(getattr(PARAMS, param_name, 0.0))


def sweep_param(
    param_name: str,
    values: list[float],
    db_path: str,
    cities: list[str] | None,
    start_date: str | None,
    end_date: str | None,
    market_noise: float,
    bankroll: float,
    seed: int,
) -> list[dict[str, Any]]:
    """
    Run backtest for each value of param_name. Returns list of result dicts.
    Returns empty list if param_name is not a valid PARAMS field.
    """
    if not hasattr(PARAMS, param_name):
        print(f"\n=== {param_name} SWEEP ===")
        print(f"  (skipped — '{param_name}' is not a field in PARAMS)")
        return []

    current_value = _get_current_value(param_name)
    results = []

    print(f"\n=== {param_name} SWEEP ===")
    print(f"{'Value':>8}  {'Trades':>7}  {'Win%':>6}  {'PnL':>10}  {'Brier':>7}  {'Sharpe':>7}  {'Note':>8}")
    print("-" * 72)

    for value in values:
        params = dataclasses.replace(PARAMS, **{param_name: value})

        result = run_backtest(
            db_path=db_path,
            params=params,
            cities=cities,
            start_date=start_date,
            end_date=end_date,
            market_noise=market_noise,
            bankroll=bankroll,
            seed=seed,
        )

        is_current = abs(value - current_value) < 1e-9
        note = "← current" if is_current else ""

        trades = result["trades_executed"]
        win_pct = f"{result['win_rate']:.1%}" if trades > 0 else "  n/a"
        pnl_str = f"${result['total_pnl']:+.2f}" if trades > 0 else "   n/a"
        brier_str = f"{result['brier_score']:.3f}"
        sharpe_str = f"{result['sharpe']:.3f}" if trades > 0 else "   n/a"

        print(
            f"{value:>8.3g}  {trades:>7d}  {win_pct:>6}  {pnl_str:>10}  "
            f"{brier_str:>7}  {sharpe_str:>7}  {note}"
        )

        results.append({
            "param_name": param_name,
            "value": value,
            "is_current": is_current,
            "trades_executed": trades,
            "win_rate": result["win_rate"],
            "total_pnl": result["total_pnl"],
            "brier_score": result["brier_score"],
            "sharpe": result["sharpe"],
        })

    return results


def _pnl_range(results: list[dict]) -> float:
    """Return PnL range (max - min) across non-degenerate values (trades > 0)."""
    pnls = [r["total_pnl"] for r in results if r["trades_executed"] > 0]
    if len(pnls) < 2:
        return 0.0
    return max(pnls) - min(pnls)


def _best_value(results: list[dict]) -> float | None:
    """Return the param value that maximises PnL (ties broken by Sharpe)."""
    valid = [r for r in results if r["trades_executed"] > 0]
    if not valid:
        return None
    return max(valid, key=lambda r: (r["total_pnl"], r["sharpe"]))["value"]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sweep trading parameters and rank by PnL impact"
    )
    parser.add_argument("--db", default="data/backtest.db")
    parser.add_argument("--param", help="Sweep a single parameter only")
    parser.add_argument("--quick", action="store_true",
                        help="Use reduced value grid (fewer runs per param)")
    parser.add_argument("--cities", nargs="+")
    parser.add_argument("--days", type=int, default=None,
                        help="Limit to last N days of available data")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--market-noise", type=float, default=0.12)
    parser.add_argument("--bankroll", type=float, default=1000.0)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    grid = SWEEPS_QUICK if args.quick else SWEEPS

    # Resolve date range from DB
    conn = open_backtest_db(args.db)
    row = conn.execute(
        "SELECT MIN(target_date), MAX(target_date) FROM settlement_cache"
    ).fetchone()
    conn.close()
    db_start = row[0] or date.today().isoformat()
    db_end = row[1] or date.today().isoformat()

    if args.start:
        start_str: str | None = args.start
    elif args.days:
        start_str = (date.fromisoformat(db_end) - timedelta(days=args.days - 1)).isoformat()
    else:
        start_str = db_start

    end_str: str | None = args.end or db_end

    # Select params to sweep
    if args.param:
        if args.param not in grid:
            print(f"ERROR: Unknown parameter '{args.param}'. Choices: {list(grid.keys())}")
            sys.exit(1)
        params_to_sweep = {args.param: grid[args.param]}
    else:
        params_to_sweep = grid

    print(f"Parameter sweep: {start_str} → {end_str}")
    print(f"Database: {args.db}")
    print(f"Parameters: {list(params_to_sweep.keys())}")
    print(f"Grid: {'quick' if args.quick else 'full'}")

    all_sweep_results: dict[str, list[dict]] = {}

    for param_name, values in params_to_sweep.items():
        sweep_results = sweep_param(
            param_name=param_name,
            values=values,
            db_path=args.db,
            cities=args.cities,
            start_date=start_str,
            end_date=end_str,
            market_noise=args.market_noise,
            bankroll=args.bankroll,
            seed=args.seed,
        )
        all_sweep_results[param_name] = sweep_results

    # Variable importance ranking
    importance: list[tuple[str, float]] = []
    for param_name, results in all_sweep_results.items():
        pnl_rng = _pnl_range(results)
        importance.append((param_name, pnl_rng))

    importance.sort(key=lambda x: x[1], reverse=True)

    print(f"\n=== VARIABLE IMPORTANCE ===")
    for rank, (param_name, pnl_rng) in enumerate(importance, 1):
        current = _get_current_value(param_name)
        best = _best_value(all_sweep_results[param_name])
        best_str = f"  → best: {best}" if best is not None and abs(best - current) > 1e-9 else ""
        print(f"#{rank:2d}  {param_name:30s}  PnL range: ${pnl_rng:+.2f}{best_str}")

    # Build optimized params
    optimized: dict[str, float] = {}
    for param_name, results in all_sweep_results.items():
        best = _best_value(results)
        if best is not None:
            optimized[param_name] = best

    # Save sweep results
    out_dir = Path("data")
    out_dir.mkdir(exist_ok=True)

    sweep_path = out_dir / "sweep_results.json"
    with open(sweep_path, "w") as f:
        json.dump(all_sweep_results, f, indent=2)
    print(f"\nSweep results saved to {sweep_path}")

    opt_path = out_dir / "optimized_params.json"
    with open(opt_path, "w") as f:
        json.dump(optimized, f, indent=2)
    print(f"Optimized params saved to {opt_path}")

    if optimized:
        print("\n=== SUGGESTED PARAMS UPDATE ===")
        print("(Only params where best ≠ current are shown)")
        shown = False
        for param_name, best_val in optimized.items():
            current = _get_current_value(param_name)
            if abs(best_val - current) > 1e-9:
                print(f"  {param_name}: {current} → {best_val}")
                shown = True
        if not shown:
            print("  (current params appear optimal for this dataset)")


if __name__ == "__main__":
    main()
