#!/usr/bin/env python3
"""
Walk-forward backtest: replay the trading pipeline against historical data.

For each date (chronologically), only uses forecasts published BEFORE that date
(stored with publish_time = target_date - 2 days in backfill_historical.py).

Usage:
    python3 scripts/walk_forward_backtest.py --db data/backtest.db
    python3 scripts/walk_forward_backtest.py --db data/backtest.db --market-noise 0.10
    python3 scripts/walk_forward_backtest.py --db data/backtest.db --base-std 4.0
    python3 scripts/walk_forward_backtest.py --db data/backtest.db --cities NYC --days 3
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import random
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.forecaster import compute_fair_value
from scripts.backfill_historical import open_backtest_db
from shared.params import PARAMS, Params
from shared.types import ModelForecast

# Thresholds generated as actual_high ± these offsets (°F)
THRESHOLD_OFFSETS = [-8, -4, -2, 2, 4, 8]
MARKET_TYPES = ["above", "below"]

DEFAULT_BANKROLL = 1000.0


def _load_forecasts_for_date(
    conn: sqlite3.Connection, city: str, target_date: str
) -> list[ModelForecast]:
    """Load all forecast rows for city/date (publish_time is already < target_date)."""
    rows = conn.execute(
        """SELECT city, target_date, model_name, predicted_high_f, predicted_low_f,
                  confidence, ensemble_members_json, run_id, publish_time, source_url, fetched_at
           FROM forecasts
           WHERE city = ? AND target_date = ?
           ORDER BY model_name""",
        (city, target_date),
    ).fetchall()

    result = []
    for row in rows:
        members_json = row["ensemble_members_json"]
        members = json.loads(members_json) if members_json else []
        result.append(
            ModelForecast(
                model_name=row["model_name"],
                city=row["city"],
                target_date=row["target_date"],
                predicted_high_f=row["predicted_high_f"],
                predicted_low_f=row["predicted_low_f"],
                confidence=row["confidence"],
                ensemble_members_f=members,
                run_id=row["run_id"] or "",
                publish_time=row["publish_time"] or "",
                source_url=row["source_url"] or "",
                fetched_at=row["fetched_at"] or "",
            )
        )
    return result


def _as_of_time_for(target_date: str) -> datetime:
    """Return the simulated evaluation time: 2 days before settlement at midnight UTC."""
    d = date.fromisoformat(target_date) - timedelta(days=2)
    return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=timezone.utc)


def _kelly_fraction(model_prob: float, market_price: float) -> float:
    """Kelly fraction for a binary bet at price market_price with model probability model_prob."""
    if market_price <= 0 or market_price >= 1:
        return 0.0
    # b = net odds per unit risked on a win
    b = (1.0 - market_price) / market_price
    k = (model_prob * b - (1.0 - model_prob)) / b
    return max(0.0, k)


def run_backtest(
    db_path: str,
    params: Params | None = None,
    cities: list[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    market_noise: float = 0.12,
    bankroll: float = DEFAULT_BANKROLL,
    seed: int = 42,
) -> dict[str, Any]:
    """
    Run a walk-forward backtest and return results dict.

    For each city × target_date with actuals in the DB:
      1. Generate synthetic markets at actual_high ± THRESHOLD_OFFSETS
      2. Simulate market price = fair_value + noise (±market_noise)
      3. Compute fair value from pre-date forecasts
      4. Apply signal filters and Kelly sizing
      5. Settle against actual temperature
    """
    if params is None:
        params = PARAMS

    conn = open_backtest_db(db_path)
    rng = random.Random(seed)

    # Resolve cities
    if cities:
        city_list = cities
    else:
        city_list = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT city FROM settlement_cache ORDER BY city"
            ).fetchall()
        ]

    # Resolve date range
    if start_date and end_date:
        date_filter_start = start_date
        date_filter_end = end_date
    elif end_date:
        date_filter_start = None
        date_filter_end = end_date
    else:
        date_filter_start = start_date
        date_filter_end = None

    # Accumulators
    markets_simulated = 0
    signals_generated = 0
    trade_log: list[dict] = []
    brier_sum = 0.0
    brier_count = 0

    by_city: dict[str, dict] = {}

    for city in sorted(city_list):
        # Fetch actuals for this city
        query = "SELECT target_date, actual_high_f FROM settlement_cache WHERE city = ?"
        qparams: list[Any] = [city]
        if date_filter_start:
            query += " AND target_date >= ?"
            qparams.append(date_filter_start)
        if date_filter_end:
            query += " AND target_date <= ?"
            qparams.append(date_filter_end)
        query += " ORDER BY target_date"

        actual_rows = conn.execute(query, qparams).fetchall()
        if not actual_rows:
            continue

        city_stats: dict[str, Any] = {
            "trades": 0, "wins": 0, "pnl": 0.0,
            "brier_sum": 0.0, "brier_count": 0,
        }

        for actual_row in actual_rows:
            target_date: str = actual_row["target_date"]
            actual_high_f: float = float(actual_row["actual_high_f"])

            # Load forecasts for this date (all have publish_time = target_date - 2 days)
            forecasts = _load_forecasts_for_date(conn, city, target_date)
            if not forecasts:
                continue

            as_of = _as_of_time_for(target_date)

            # Consensus from forecasts (used for bracket distance guard)
            consensus_f_cache: dict[tuple, float] = {}

            for offset in THRESHOLD_OFFSETS:
                threshold = round(actual_high_f + offset)

                for market_type in MARKET_TYPES:
                    # Both "above" and "below" markets use high_f as the
                    # threshold (see _compute_fair_value_for_market).
                    # low_f is only for "band" markets.
                    high_f = float(threshold)
                    low_f = None

                    # Compute fair value
                    fv_result = compute_fair_value(
                        forecasts=forecasts,
                        city=city,
                        target_date=target_date,
                        market_type=market_type,
                        high_f=high_f,
                        low_f=low_f,
                        params=params,
                        conn=conn,
                        use_mc=getattr(params, "use_monte_carlo", True),
                        as_of_time=as_of,
                        cutoff_date=target_date,
                    )
                    fair_value, consensus_f, std_f, n_models = fv_result

                    if fair_value is None:
                        continue

                    markets_simulated += 1

                    # Actual outcome for this market
                    # Use >= for "above" (consistent with Kalshi settlement rules)
                    if market_type == "above":
                        outcome = 1.0 if actual_high_f >= threshold else 0.0
                    else:
                        outcome = 1.0 if actual_high_f < threshold else 0.0

                    # Brier score (over all evaluated markets)
                    brier_sum += (fair_value - outcome) ** 2
                    brier_count += 1
                    city_stats["brier_sum"] += (fair_value - outcome) ** 2
                    city_stats["brier_count"] += 1

                    # Simulate market price: fair_value + noise (±market_noise)
                    noise = rng.uniform(-market_noise, market_noise)
                    market_price = max(0.05, min(0.95, fair_value + noise))

                    # --- Signal filters ---

                    # Bracket distance guard: skip if threshold too close to consensus
                    bracket_dist = abs(threshold - consensus_f)
                    if bracket_dist < params.bracket_distance_min_f:
                        continue

                    # Determine side
                    if fair_value > market_price:
                        side = "YES"
                        eff_model_prob = fair_value
                        eff_price = market_price
                        eff_outcome = outcome
                    else:
                        side = "NO"
                        eff_model_prob = 1.0 - fair_value
                        eff_price = 1.0 - market_price
                        eff_outcome = 1.0 - outcome

                    edge = eff_model_prob - eff_price

                    # Raw edge must be positive
                    if edge <= 0:
                        continue

                    signals_generated += 1

                    # Cost filter: skip contracts where model is systematically miscalibrated.
                    # Very cheap contracts (eff_price < 0.30) are "long shots" where the
                    # Gaussian model overestimates tail probabilities — avoid them.
                    # Very expensive contracts (eff_price >= 0.85) require too-high win rates.
                    if eff_price < 0.30:
                        continue
                    if eff_price >= 0.85:
                        continue

                    # Edge threshold
                    if edge < params.min_executable_edge:
                        continue

                    # Kelly sizing
                    kelly = _kelly_fraction(eff_model_prob, eff_price)
                    kelly = min(kelly, params.max_kelly_fraction)

                    if kelly < params.min_kelly_fraction:
                        continue

                    # Execute trade
                    bet_size = bankroll * kelly
                    # PnL: spend bet_size at eff_price, receive 1-per-contract if win
                    # contracts = bet_size / eff_price
                    # pnl = contracts * eff_outcome - bet_size
                    contracts = bet_size / eff_price
                    pnl = contracts * eff_outcome - bet_size

                    won = eff_outcome == 1.0

                    trade_log.append({
                        "city": city,
                        "target_date": target_date,
                        "market_type": market_type,
                        "threshold": threshold,
                        "side": side,
                        "fair_value": round(fair_value, 4),
                        "market_price": round(market_price, 4),
                        "eff_price": round(eff_price, 4),
                        "edge": round(edge, 4),
                        "kelly": round(kelly, 4),
                        "bet_size": round(bet_size, 2),
                        "pnl": round(pnl, 2),
                        "won": won,
                        "actual_high_f": actual_high_f,
                        "consensus_f": round(consensus_f, 2),
                        "n_models": n_models,
                    })

                    city_stats["trades"] += 1
                    city_stats["wins"] += int(won)
                    city_stats["pnl"] += pnl

        by_city[city] = city_stats

    conn.close()

    # Aggregate results
    total_trades = sum(s["trades"] for s in by_city.values())
    total_wins = sum(s["wins"] for s in by_city.values())
    total_pnl = sum(s["pnl"] for s in by_city.values())
    brier_score = brier_sum / brier_count if brier_count > 0 else float("nan")

    # Per-city summary
    city_summary: dict[str, dict] = {}
    for city, s in sorted(by_city.items()):
        if s["trades"] == 0:
            continue
        city_brier = s["brier_sum"] / s["brier_count"] if s["brier_count"] > 0 else float("nan")
        city_summary[city] = {
            "trades": s["trades"],
            "win_rate": s["wins"] / s["trades"] if s["trades"] > 0 else 0.0,
            "pnl": round(s["pnl"], 2),
            "brier": round(city_brier, 3),
        }

    # Sharpe (per-trade)
    if len(trade_log) > 1:
        pnls = [t["pnl"] for t in trade_log]
        mean_pnl = sum(pnls) / len(pnls)
        var_pnl = sum((p - mean_pnl) ** 2 for p in pnls) / len(pnls)
        std_pnl = math.sqrt(var_pnl) if var_pnl > 0 else 0.0
        sharpe = (mean_pnl / std_pnl * math.sqrt(252)) if std_pnl > 0 else 0.0
    else:
        sharpe = 0.0

    return {
        "cities": sorted(city_list),
        "markets_simulated": markets_simulated,
        "signals_generated": signals_generated,
        "trades_executed": total_trades,
        "win_rate": total_wins / total_trades if total_trades > 0 else 0.0,
        "total_pnl": round(total_pnl, 2),
        "avg_pnl_per_trade": round(total_pnl / total_trades, 2) if total_trades > 0 else 0.0,
        "brier_score": round(brier_score, 3),
        "sharpe": round(sharpe, 3),
        "by_city": city_summary,
        "trade_log": trade_log,
    }


def _print_results(results: dict, start_date: str, end_date: str) -> None:
    cities = results["cities"]
    n_days = (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days + 1

    print(f"\n=== WALK-FORWARD BACKTEST ===")
    print(f"Period: {start_date} to {end_date} ({n_days} days, {len(cities)} cities)")
    print(f"Markets simulated: {results['markets_simulated']:,}")
    print(f"Signals generated: {results['signals_generated']:,}")
    print(f"Trades executed:   {results['trades_executed']:,}")

    if results["trades_executed"] > 0:
        print(f"Win rate:          {results['win_rate']:.1%}")
        print(f"Total PnL:         ${results['total_pnl']:+.2f}")
        print(f"Avg PnL/trade:     ${results['avg_pnl_per_trade']:+.2f}")
        print(f"Sharpe (per-trade):{results['sharpe']:.3f}")
    print(f"Brier score:       {results['brier_score']:.3f}")

    if results["by_city"]:
        print("\nPer-city breakdown:")
        for city, cs in sorted(results["by_city"].items()):
            print(
                f"  {city:4s}: {cs['trades']:3d} trades, "
                f"{cs['win_rate']:.0%} win, "
                f"${cs['pnl']:+.2f}, "
                f"Brier {cs['brier']:.3f}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Walk-forward backtest using historical data in backtest.db"
    )
    parser.add_argument("--db", default="data/backtest.db")
    parser.add_argument("--market-noise", type=float, default=0.12,
                        help="Noise added to fair_value to simulate market prices (default 0.12). "
                             "Must exceed min_executable_edge (0.10) to allow any trades.")
    parser.add_argument("--base-std", type=float, default=None,
                        help="Override params.base_std_f")
    parser.add_argument("--cities", nargs="+")
    parser.add_argument("--days", type=int, default=None,
                        help="Limit to last N days of available data")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--bankroll", type=float, default=DEFAULT_BANKROLL)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", default="data/backtest_results.json",
                        help="Path to write JSON results")
    args = parser.parse_args()

    # Build params
    params = PARAMS
    if args.base_std is not None:
        params = dataclasses.replace(params, base_std_f=args.base_std)

    # Resolve date range
    conn = open_backtest_db(args.db)
    date_bounds = conn.execute(
        "SELECT MIN(target_date), MAX(target_date) FROM settlement_cache"
    ).fetchone()
    conn.close()

    db_start = date_bounds[0] or date.today().isoformat()
    db_end = date_bounds[1] or date.today().isoformat()

    if args.start:
        start_str = args.start
    elif args.days:
        start_str = (date.fromisoformat(db_end) - timedelta(days=args.days - 1)).isoformat()
    else:
        start_str = db_start

    end_str = args.end or db_end

    print(f"Running backtest: {start_str} → {end_str}")
    print(f"Database: {args.db}")
    print(f"Market noise: ±{args.market_noise:.0%}")

    results = run_backtest(
        db_path=args.db,
        params=params,
        cities=args.cities,
        start_date=start_str,
        end_date=end_str,
        market_noise=args.market_noise,
        bankroll=args.bankroll,
        seed=args.seed,
    )

    _print_results(results, start_str, end_str)

    # Save results
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        # Exclude trade_log from summary file to keep it small; store separately
        summary = {k: v for k, v in results.items() if k != "trade_log"}
        json.dump(summary, f, indent=2)
    print(f"\nResults saved to {args.output}")

    # Save detailed trade log
    log_path = out_path.parent / "backtest_trade_log.json"
    with open(log_path, "w") as f:
        json.dump(results["trade_log"], f, indent=2)
    print(f"Trade log saved to {log_path}")


if __name__ == "__main__":
    main()
