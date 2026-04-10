#!/usr/bin/env python3
"""
Filter impact test harness.

For each filter, runs the backtest twice (filter ON vs OFF) and compares
trades, win rate, PnL, and Sharpe.

Usage:
    python3 scripts/test_filter_impact.py --db data/backtest.db --cities NYC CHI DEN LA SEA PHX --days 90
    python3 scripts/test_filter_impact.py --db data/backtest.db --all
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import statistics
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from scripts.walk_forward_backtest import run_backtest
from shared.params import PARAMS, Params


def _date_range(days: int) -> tuple[str, str]:
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    return start.isoformat(), end.isoformat()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sharpe(trades: list[dict]) -> float:
    pnls = [t.get("pnl", 0.0) for t in trades]
    if len(pnls) < 2:
        return 0.0
    m = statistics.mean(pnls)
    s = statistics.stdev(pnls)
    return m / s if s > 0 else 0.0


def _run(
    db_path: str,
    cities: list[str],
    days: int,
    params: Params,
    label: str,
) -> dict[str, Any]:
    start_date, end_date = _date_range(days)
    result = run_backtest(
        db_path=db_path,
        cities=cities,
        start_date=start_date,
        end_date=end_date,
        params=params,
        market_noise=0.12,
        bankroll=1000.0,
        seed=42,
    )
    trades = result.get("trade_log", [])
    wins = [t for t in trades if t.get("pnl", 0) > 0]
    win_pct = len(wins) / len(trades) * 100 if trades else 0.0
    total_pnl = sum(t.get("pnl", 0) for t in trades)
    sharpe = _sharpe(trades)
    return {
        "label": label,
        "trades": len(trades),
        "win_pct": win_pct,
        "pnl": total_pnl,
        "sharpe": sharpe,
    }


def _print_comparison(
    name: str,
    on: dict,
    off: dict,
) -> str:
    pnl_diff = off["pnl"] - on["pnl"]
    verdict = "REMOVE" if off["pnl"] > on["pnl"] else "KEEP"
    lines = [
        f"\n=== {name} ===",
        f"  ON:  {on['trades']:4d} trades, {on['win_pct']:.0f}% win, ${on['pnl']:+.2f}, Sharpe {on['sharpe']:.2f}",
        f"  OFF: {off['trades']:4d} trades, {off['win_pct']:.0f}% win, ${off['pnl']:+.2f}, Sharpe {off['sharpe']:.2f}",
        f"  VERDICT: {verdict} — PnL delta ${pnl_diff:+.2f} from disabling",
    ]
    print("\n".join(lines))
    return verdict


# ---------------------------------------------------------------------------
# Filter tests
# ---------------------------------------------------------------------------

def test_skip_same_day(db_path: str, cities: list[str], days: int) -> dict:
    on = _run(db_path, cities, days, dataclasses.replace(PARAMS, skip_same_day_markets=True), "skip_same_day=ON")
    off = _run(db_path, cities, days, dataclasses.replace(PARAMS, skip_same_day_markets=False), "skip_same_day=OFF")
    verdict = _print_comparison("skip_same_day_markets", on, off)
    return {"on": on, "off": off, "verdict": verdict, "pnl_impact": off["pnl"] - on["pnl"]}


def test_bracket_distance(db_path: str, cities: list[str], days: int) -> dict:
    on = _run(db_path, cities, days, dataclasses.replace(PARAMS, bracket_distance_min_f=6.0), "bracket_dist=6.0")
    off2 = _run(db_path, cities, days, dataclasses.replace(PARAMS, bracket_distance_min_f=2.0), "bracket_dist=2.0")
    off0 = _run(db_path, cities, days, dataclasses.replace(PARAMS, bracket_distance_min_f=0.0), "bracket_dist=0.0")
    print(f"\n=== bracket_distance_min_f ===")
    print(f"  6.0: {on['trades']:4d} trades, {on['win_pct']:.0f}% win, ${on['pnl']:+.2f}, Sharpe {on['sharpe']:.2f}")
    print(f"  2.0: {off2['trades']:4d} trades, {off2['win_pct']:.0f}% win, ${off2['pnl']:+.2f}, Sharpe {off2['sharpe']:.2f}")
    print(f"  0.0: {off0['trades']:4d} trades, {off0['win_pct']:.0f}% win, ${off0['pnl']:+.2f}, Sharpe {off0['sharpe']:.2f}")
    best_val = max([(on["pnl"], 6.0), (off2["pnl"], 2.0), (off0["pnl"], 0.0)], key=lambda x: x[0])
    verdict = f"BEST={best_val[1]}"
    print(f"  VERDICT: {verdict}")
    return {"6.0": on, "2.0": off2, "0.0": off0, "verdict": verdict}


def test_min_executable_edge(db_path: str, cities: list[str], days: int) -> dict:
    results = {}
    for edge in [0.03, 0.06, 0.08, 0.10, 0.12, 0.15]:
        r = _run(db_path, cities, days, dataclasses.replace(PARAMS, min_executable_edge=edge), f"min_edge={edge}")
        results[str(edge)] = r
    print(f"\n=== min_executable_edge ===")
    for edge_str, r in results.items():
        print(f"  {edge_str}: {r['trades']:4d} trades, {r['win_pct']:.0f}% win, ${r['pnl']:+.2f}, Sharpe {r['sharpe']:.2f}")
    best = max(results.items(), key=lambda x: x[1]["pnl"])
    print(f"  VERDICT: BEST={best[0]} (${best[1]['pnl']:+.2f})")
    return {**results, "verdict": f"BEST={best[0]}"}


def test_price_cap(db_path: str, cities: list[str], days: int) -> dict:
    # The eff_price >= 0.85 filter is in walk_forward_backtest.py directly
    # We can't disable it through params, so this test is informational only.
    # Instead test min_entry_price which IS a params-based filter
    print(f"\n=== price cap (informational — hardcoded in backtest) ===")
    print(f"  Current: eff_price < 0.30 skip, eff_price >= 0.85 skip")
    print(f"  VERDICT: Already validated via test_production_bugs.py — KEEP")
    return {"verdict": "KEEP — validated"}


def test_open_interest(db_path: str, cities: list[str], days: int) -> dict:
    on = _run(db_path, cities, days, dataclasses.replace(PARAMS, min_open_interest=20), "oi>=20")
    off = _run(db_path, cities, days, dataclasses.replace(PARAMS, min_open_interest=0), "oi>=0")
    verdict = _print_comparison("min_open_interest", on, off)
    return {"on": on, "off": off, "verdict": verdict, "pnl_impact": off["pnl"] - on["pnl"]}


def test_kelly_fraction(db_path: str, cities: list[str], days: int) -> dict:
    results = {}
    for maxk in [0.01, 0.02, 0.05, 0.10, 0.15, 0.20]:
        r = _run(db_path, cities, days, dataclasses.replace(PARAMS, max_kelly_fraction=maxk), f"max_kelly={maxk}")
        results[str(maxk)] = r
    print(f"\n=== max_kelly_fraction ===")
    for k, r in results.items():
        print(f"  {k}: {r['trades']:4d} trades, {r['win_pct']:.0f}% win, ${r['pnl']:+.2f}, Sharpe {r['sharpe']:.2f}")
    best = max(results.items(), key=lambda x: x[1]["pnl"])
    print(f"  VERDICT: BEST={best[0]} (${best[1]['pnl']:+.2f})")
    return {**results, "verdict": f"BEST={best[0]}"}


def test_underperforming_cities(db_path: str, cities: list[str], days: int) -> dict:
    on = _run(db_path, cities, days, dataclasses.replace(PARAMS, underperforming_cities_exclude=set()), "exclude=none")
    # Simulate having a city excluded
    all_cities_set = set(cities)
    worst_city = cities[0] if cities else "NYC"
    off = _run(db_path, cities, days, dataclasses.replace(PARAMS, underperforming_cities_exclude={worst_city}), f"exclude={worst_city}")
    verdict = _print_comparison("underperforming_cities_exclude", on, off)
    return {"on": on, "off": off, "verdict": verdict, "pnl_impact": off["pnl"] - on["pnl"]}


def test_base_std_f(db_path: str, cities: list[str], days: int) -> dict:
    results = {}
    for std in [2.0, 3.0, 4.0, 5.0, 6.0]:
        r = _run(db_path, cities, days, dataclasses.replace(PARAMS, base_std_f=std), f"base_std={std}")
        results[str(std)] = r
    print(f"\n=== base_std_f ===")
    for k, r in results.items():
        print(f"  {k}: {r['trades']:4d} trades, {r['win_pct']:.0f}% win, ${r['pnl']:+.2f}, Sharpe {r['sharpe']:.2f}")
    best = max(results.items(), key=lambda x: x[1]["pnl"])
    print(f"  VERDICT: BEST={best[0]} (${best[1]['pnl']:+.2f})")
    return {**results, "verdict": f"BEST={best[0]}"}


# ---------------------------------------------------------------------------
# Grid search (Phase 5)
# ---------------------------------------------------------------------------

def grid2d(db_path: str, cities: list[str], days: int) -> dict:
    """Grid search over base_std_f × min_executable_edge."""
    print("\n=== GRID 2D: base_std_f × min_executable_edge ===")
    best_pnl = float("-inf")
    best_params = None
    results = {}
    for std in [3.0, 3.5, 4.0, 4.5, 5.0]:
        for edge in [0.03, 0.05, 0.07, 0.10]:
            p = dataclasses.replace(PARAMS, base_std_f=std, min_executable_edge=edge)
            r = _run(db_path, cities, days, p, f"std={std},edge={edge}")
            key = f"std={std},edge={edge}"
            results[key] = r
            print(f"  std={std} edge={edge}: {r['trades']:4d} trades, "
                  f"{r['win_pct']:.0f}% win, ${r['pnl']:+.2f}")
            if r["pnl"] > best_pnl:
                best_pnl = r["pnl"]
                best_params = {"base_std_f": std, "min_executable_edge": edge}
    print(f"\n  BEST: {best_params} → ${best_pnl:+.2f}")
    return {"results": results, "best": best_params, "best_pnl": best_pnl}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Test filter impact on backtest PnL")
    parser.add_argument("--db", default="data/backtest.db")
    parser.add_argument("--cities", nargs="+", default=["NYC", "CHI", "DEN", "LA", "SEA", "PHX", "ATL"])
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--all", action="store_true", help="Run all filter tests")
    parser.add_argument("--filter", choices=[
        "skip_same_day", "bracket_distance", "min_edge", "price_cap",
        "open_interest", "kelly", "underperforming", "base_std", "grid2d",
    ])
    args = parser.parse_args()

    print(f"Filter impact test: {len(args.cities)} cities, {args.days} days")
    print(f"Cities: {args.cities}")

    all_results = {}

    if args.all or args.filter == "skip_same_day":
        all_results["skip_same_day_markets"] = test_skip_same_day(args.db, args.cities, args.days)
    if args.all or args.filter == "bracket_distance":
        all_results["bracket_distance_min_f"] = test_bracket_distance(args.db, args.cities, args.days)
    if args.all or args.filter == "min_edge":
        all_results["min_executable_edge"] = test_min_executable_edge(args.db, args.cities, args.days)
    if args.all or args.filter == "price_cap":
        all_results["price_cap"] = test_price_cap(args.db, args.cities, args.days)
    if args.all or args.filter == "open_interest":
        all_results["min_open_interest"] = test_open_interest(args.db, args.cities, args.days)
    if args.all or args.filter == "kelly":
        all_results["max_kelly_fraction"] = test_kelly_fraction(args.db, args.cities, args.days)
    if args.all or args.filter == "underperforming":
        all_results["underperforming_cities"] = test_underperforming_cities(args.db, args.cities, args.days)
    if args.all or args.filter == "base_std":
        all_results["base_std_f"] = test_base_std_f(args.db, args.cities, args.days)
    if args.filter == "grid2d":
        all_results["grid2d"] = grid2d(args.db, args.cities, args.days)

    if all_results:
        out_path = "data/filter_impact_results.json"
        with open(out_path, "w") as f:
            json.dump(all_results, f, indent=2, default=str)
        print(f"\nResults saved to {out_path}")


if __name__ == "__main__":
    main()
