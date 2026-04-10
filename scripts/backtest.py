"""
Backtest trading strategy over real exchange data from Kalshi and Polymarket.

Loads real settled markets from kalshi_markets/polymarket_markets (populated
by scripts/backfill.py), runs the full signal pipeline, and settles against
the actual exchange result.

Usage:
    python3 scripts/backtest.py                           # backtest with real data
    python3 scripts/backtest.py --sweep                   # sweep all variables
    python3 scripts/backtest.py --sweep base_std_f        # sweep one variable
    python3 scripts/backtest.py --optimize                # DE optimization
    python3 scripts/backtest.py --optimize --max-evals 50 # quick test
    python3 scripts/backtest.py --apply-optimized         # apply stored result
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.forecaster import compute_fair_value
from shared.params import PARAMS, Params
from shared.types import ModelForecast

_DEFAULT_CITIES = ["NYC", "CHI", "LA", "DC", "SF", "HOU", "MIA", "BOS"]

# Variables to sweep and their candidate values
_SWEEP_VARS: dict[str, list[float]] = {
    "base_std_f":             [3.0, 4.0, 5.0, 6.0, 7.0, 8.0],
    "min_executable_edge":    [0.03, 0.04, 0.05, 0.06, 0.07, 0.08],
    "bracket_distance_min_f": [2.0, 2.5, 3.0, 3.5, 4.0],
    "max_kelly_fraction":     [0.10, 0.15, 0.20, 0.25, 0.30],
    "temp_scaling_T":         [0.7, 0.8, 0.9, 1.0, 1.1, 1.2],
    "anomaly_z_threshold":    [1.5, 2.0, 2.5, 3.0],
    "anomaly_dampen_factor":  [0.0, 0.05, 0.10, 0.15, 0.20],
}

# Bounds for DE optimization (same variables)
_OPT_BOUNDS: dict[str, tuple[float, float]] = {
    "base_std_f":             (2.5, 10.0),
    "min_executable_edge":    (0.03, 0.10),
    "bracket_distance_min_f": (2.0, 5.0),
    "max_kelly_fraction":     (0.10, 0.35),
    "temp_scaling_T":         (0.7, 1.5),
    "anomaly_z_threshold":    (1.5, 3.0),
    "anomaly_dampen_factor":  (0.0, 0.25),
}


# ── DB ────────────────────────────────────────────────────────────────────────

def _get_conn() -> sqlite3.Connection:
    db_path = Path(__file__).parent.parent / "data" / "bot.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone())


# ── Data loading ──────────────────────────────────────────────────────────────

def _load_backtest_data(
    conn: sqlite3.Connection,
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> list[dict[str, Any]]:
    """
    Load all real settled markets that also have forecast data.
    Returns a list of market records sorted by target_date, each with
    'forecasts' pre-attached.
    """
    records: list[dict[str, Any]] = []

    # Date filter clauses
    date_filter = ""
    date_params: list = []
    if start:
        date_filter += " AND target_date >= ?"
        date_params.append(start)
    if end:
        date_filter += " AND target_date <= ?"
        date_params.append(end)

    # Kalshi settled markets
    if _table_exists(conn, "kalshi_markets"):
        rows = conn.execute(
            f"""SELECT ticker, city, target_date, market_type,
                       threshold_f, low_f, result, last_price, close_time,
                       actual_high_f, volume
                FROM kalshi_markets
                WHERE result IS NOT NULL
                  AND threshold_f IS NOT NULL
                  {date_filter}
                ORDER BY target_date""",
            date_params,
        ).fetchall()
        for r in rows:
            records.append({
                "ticker": r["ticker"],
                "exchange": "kalshi",
                "city": r["city"],
                "target_date": r["target_date"],
                "market_type": r["market_type"] or "above",
                "threshold_f": float(r["threshold_f"]),
                "low_f": float(r["low_f"]) if r["low_f"] else None,
                "result": (r["result"] or "").lower(),
                "last_price": float(r["last_price"]) if r["last_price"] else None,
                "close_time": r["close_time"],
                "actual_high_f": float(r["actual_high_f"]) if r["actual_high_f"] else None,
                "volume": float(r["volume"]) if r["volume"] else 0.0,
            })

    # Polymarket resolved markets
    if _table_exists(conn, "polymarket_markets"):
        # Fetch new columns if they exist; fall back gracefully
        try:
            rows = conn.execute(
                f"""SELECT condition_id, city, target_date, market_type,
                           threshold_f, low_f, result, yes_price_final,
                           yes_price_trading, actual_high_f, end_date,
                           volume, enable_order_book
                    FROM polymarket_markets
                    WHERE result IS NOT NULL
                      AND threshold_f IS NOT NULL
                      AND (enable_order_book IS NULL OR enable_order_book = 1)
                      {date_filter}
                    ORDER BY target_date""",
                date_params,
            ).fetchall()
        except Exception:
            rows = conn.execute(
                f"""SELECT condition_id, city, target_date, market_type,
                           threshold_f, low_f, result, yes_price_final,
                           NULL as yes_price_trading, NULL as actual_high_f,
                           end_date, volume, NULL as enable_order_book
                    FROM polymarket_markets
                    WHERE result IS NOT NULL
                      AND threshold_f IS NOT NULL
                      {date_filter}
                    ORDER BY target_date""",
                date_params,
            ).fetchall()
        for r in rows:
            result_str = (r["result"] or "").lower()
            # Normalize various result formats
            if result_str in ("yes", "1", "true", "win"):
                result_norm = "yes"
            elif result_str in ("no", "0", "false", "loss"):
                result_norm = "no"
            else:
                continue  # skip unparseable
            # Prefer pre-settlement trading price over final settlement price
            last_price = (
                float(r["yes_price_trading"])
                if r["yes_price_trading"] is not None
                else (float(r["yes_price_final"]) if r["yes_price_final"] else None)
            )
            records.append({
                "ticker": r["condition_id"],
                "exchange": "polymarket",
                "city": r["city"],
                "target_date": r["target_date"],
                "market_type": r["market_type"] or "above",
                "threshold_f": float(r["threshold_f"]),
                "low_f": float(r["low_f"]) if r["low_f"] else None,
                "result": result_norm,
                "last_price": last_price,
                "close_time": r["end_date"],
                "actual_high_f": float(r["actual_high_f"]) if r["actual_high_f"] else None,
                "volume": float(r["volume"]) if r["volume"] else 0.0,
            })

    if not records:
        return []

    # Collect all (city, date) pairs and load forecasts in one query
    city_dates = {(r["city"], r["target_date"]) for r in records}
    # Build forecast dict: {(city, date): [ModelForecast, ...]}
    forecast_map: dict[tuple[str, str], list[ModelForecast]] = {}
    for city, target_date in city_dates:
        fc_rows = conn.execute(
            """SELECT city, target_date, model_name, predicted_high_f, predicted_low_f,
                      run_id, publish_time, source_url, fetched_at
               FROM forecasts
               WHERE city=? AND target_date=? AND predicted_high_f IS NOT NULL
                 AND (publish_time IS NULL OR publish_time < target_date)
               ORDER BY fetched_at DESC""",
            (city, target_date),
        ).fetchall()
        forecasts = []
        for fc in fc_rows:
            forecasts.append(ModelForecast(
                city=fc["city"],
                target_date=fc["target_date"],
                model_name=fc["model_name"],
                predicted_high_f=float(fc["predicted_high_f"]),
                predicted_low_f=float(fc["predicted_low_f"]) if fc["predicted_low_f"] else None,
                run_id=fc["run_id"] or "backfill",
                publish_time=fc["publish_time"] or target_date + "T00:00:00+00:00",
                source_url=fc["source_url"] or "backfill",
                fetched_at=fc["fetched_at"] or target_date + "T00:00:00+00:00",
            ))
        if forecasts:
            forecast_map[(city, target_date)] = forecasts

    # Attach forecasts — only keep records that have forecast data
    result = []
    for r in records:
        key = (r["city"], r["target_date"])
        fcs = forecast_map.get(key)
        if fcs:
            r["forecasts"] = fcs
            result.append(r)

    return sorted(result, key=lambda r: r["target_date"])


def _get_candle_entry_price(
    conn: sqlite3.Connection,
    ticker: str,
    close_time: Optional[str],
    exchange: str,
) -> Optional[float]:
    """Get representative entry price from candle data (12-48h before settlement)."""
    if exchange == "kalshi" and close_time and _table_exists(conn, "kalshi_candles"):
        try:
            row = conn.execute(
                """SELECT AVG(COALESCE(yes_ask, price_close, price_mean)) as mean_price
                   FROM kalshi_candles
                   WHERE ticker = ?
                     AND timestamp < datetime(?, '-12 hours')
                     AND timestamp > datetime(?, '-48 hours')
                     AND COALESCE(yes_ask, price_close, price_mean) IS NOT NULL""",
                (ticker, close_time, close_time),
            ).fetchone()
            if row and row["mean_price"] is not None:
                return float(row["mean_price"])
        except Exception:
            pass
    elif exchange == "polymarket" and close_time and _table_exists(conn, "polymarket_candles"):
        try:
            row = conn.execute(
                """SELECT AVG(price) as mean_price
                   FROM polymarket_candles
                   WHERE condition_id = ?
                     AND timestamp < datetime(?, '-12 hours')
                     AND timestamp > datetime(?, '-48 hours')
                     AND price IS NOT NULL""",
                (ticker, close_time, close_time),
            ).fetchone()
            if row and row["mean_price"] is not None:
                return float(row["mean_price"])
        except Exception:
            pass
    return None


# ── Core evaluation ───────────────────────────────────────────────────────────

def _run_backtest_on_data(
    records: list[dict[str, Any]],
    params: Params,
    conn: Optional[sqlite3.Connection] = None,
    use_mc: bool = False,
    config: Optional[dict] = None,
) -> dict[str, Any]:
    """
    Run the signal pipeline over pre-loaded market+forecast records.
    Returns a results dict. conn is used for candle price lookup only.

    Two-pass design:
      Pass 1 — filter records into raw_signals (no PnL yet).
      Pass 2 — group by ticker for tranche logic, then compute PnL per position.

    config: optional dict of strategy-rule overrides (used by autoresearch sweep).
    """
    CORE_CITIES = {"NYC", "LON", "DAL", "ATL", "CHI", "SEA", "MIA", "HOU", "LA",
                   "SF", "AUS", "DEN"}
    _CITY_MAE_PENALTY: dict[str, float] = {
        "NYC": 0.0, "LON": 0.0, "DAL": 0.0, "ATL": 0.0,
        "CHI": 0.01, "MIA": 0.01, "HOU": 0.01,
        "SEA": 0.02, "LA": 0.03,
        "SF": 0.02, "AUS": 0.02, "DEN": 0.02,
    }

    # ── Config overrides (for autoresearch parameter sweep) ───────────────────
    _cfg = config or {}
    _core_cities: set[str] = (
        set(_cfg["CORE_CITIES"]) if "CORE_CITIES" in _cfg else CORE_CITIES
    )
    _cheap_threshold = float(_cfg.get("cheap_bucket_threshold", 0.15))
    _cheap_min_edge_floor = float(_cfg.get("cheap_min_edge_floor", 0.12))
    _expensive_threshold = float(_cfg.get("expensive_bucket_threshold", 0.65))
    _disagree_high = float(_cfg.get("disagreement_high_threshold", 8.0))
    _disagree_low = float(_cfg.get("disagreement_low_threshold", 3.0))
    _disagree_high_mult = float(_cfg.get("disagreement_high_multiplier", 1.5))
    _disagree_low_mult = float(_cfg.get("disagreement_low_multiplier", 0.8))
    _basket_min_group = int(_cfg.get("basket_min_group", 2))
    _basket_max_pos = int(_cfg.get("basket_max_positions", 5))
    _basket_total_size = float(_cfg.get("basket_total_size", 5.0))
    _conv_edge_low = float(_cfg.get("convergence_edge_low", 0.02))
    _conv_edge_high = float(_cfg.get("convergence_edge_high", 0.05))

    # ── Pass 1: collect valid signals ─────────────────────────────────────────
    raw_signals: list[dict[str, Any]] = []

    for rec in records:
        forecasts = rec.get("forecasts", [])
        if not forecasts:
            continue

        city = rec["city"]
        if city not in _core_cities:
            continue

        target_date = rec["target_date"]
        market_type = rec["market_type"]
        threshold_f = rec["threshold_f"]
        low_f = rec["low_f"]
        exchange = rec["exchange"]
        result = rec["result"]  # "yes" or "no"
        outcome = 1.0 if result == "yes" else 0.0

        # Compute fair value through canonical pipeline
        fair_value, consensus_f, std_f, n_models = compute_fair_value(
            forecasts, city, target_date, market_type,
            high_f=threshold_f, low_f=low_f,
            params=params, conn=conn, use_mc=params.use_monte_carlo,
        )

        if fair_value is None or n_models == 0:
            continue

        # Bracket distance filter
        if consensus_f is not None:
            dist = abs(threshold_f - consensus_f)
            if dist < params.bracket_distance_min_f:
                continue

        # Market price: try candles first, fall back to last_price
        market_price: Optional[float] = None
        if conn is not None:
            market_price = _get_candle_entry_price(
                conn, rec["ticker"], rec["close_time"], exchange
            )
        if market_price is None:
            market_price = rec.get("last_price")
        if market_price is None or market_price <= 0.01 or market_price >= 0.99:
            continue

        edge = fair_value - market_price

        # Skip expensive YES contracts — poor risk/reward
        if market_price >= _expensive_threshold:
            continue

        # Forecast disagreement filter (Change 3): compute raw model spread
        relevant_fcs = [f for f in forecasts if f.city == city and f.target_date == target_date]
        raw_highs_for_spread = [f.predicted_high_f for f in relevant_fcs]
        if len(raw_highs_for_spread) >= 2:
            model_spread = max(raw_highs_for_spread) - min(raw_highs_for_spread)
        else:
            model_spread = 0.0

        # City-specific min_edge based on forecast difficulty
        min_edge = params.min_executable_edge + _CITY_MAE_PENALTY.get(city, 0.02)
        if market_price < _cheap_threshold:
            min_edge = max(min_edge, _cheap_min_edge_floor)

        # Scale min_edge by model disagreement
        if n_models >= 2:
            if model_spread > _disagree_high:
                min_edge *= _disagree_high_mult   # high disagreement: demand more edge
            elif model_spread < _disagree_low:
                min_edge *= _disagree_low_mult    # tight agreement: allow less edge

        if abs(edge) < min_edge:
            continue

        side = "YES" if edge > 0 else "NO"

        # Band and above markets: YES is systematically overpriced — skip YES side
        if market_type in ("band", "above") and side == "YES":
            continue

        brier = (fair_value - outcome) ** 2
        mae_f = abs(consensus_f - rec["actual_high_f"]) if (
            consensus_f is not None and rec.get("actual_high_f") is not None
        ) else None

        raw_signals.append({
            "city": city,
            "target_date": target_date,
            "exchange": exchange,
            "ticker": rec["ticker"],
            "market_type": market_type,
            "threshold_f": threshold_f,
            "market_price": market_price,
            "fair_value": fair_value,
            "consensus_f": consensus_f,
            "actual_high_f": rec.get("actual_high_f"),
            "side": side,
            "edge": abs(edge),
            "outcome": outcome,
            "brier": brier,
            "n_models": n_models,
            "mae_f": mae_f,
            "model_spread": model_spread,
        })

    # ── Band-surface basket grouping (Change 1) ───────────────────────────────
    # For each (city, target_date) with >= 3 band-NO signals, form a basket:
    # rank by edge, take up to 5, distribute total size of 3.0 across them.
    basket_group_map: dict[tuple[str, str], list[int]] = {}
    for i, sig in enumerate(raw_signals):
        if sig["market_type"] == "band" and sig["side"] == "NO":
            key = (sig["city"], sig["target_date"])
            basket_group_map.setdefault(key, []).append(i)

    basket_indices: set[int] = set()    # selected basket signal indices
    excluded_indices: set[int] = set()  # overflow signals crowded out
    n_baskets_formed = 0

    for key, indices in basket_group_map.items():
        if len(indices) < _basket_min_group:
            continue
        ranked = sorted(indices, key=lambda idx: raw_signals[idx]["edge"], reverse=True)
        selected = ranked[:_basket_max_pos]
        n_selected = len(selected)
        basket_size_each = round(_basket_total_size / n_selected, 6)
        for idx in selected:
            raw_signals[idx]["in_basket"] = True
            raw_signals[idx]["basket_size"] = basket_size_each
            basket_indices.add(idx)
        for idx in ranked[_basket_max_pos:]:
            excluded_indices.add(idx)
        n_baskets_formed += 1

    # ── Pass 2: tranche grouping — multi-entry per ticker ────────────────────
    # Each ticker maps to one position. If the same ticker appears again with
    # edge at least 0.02 wider than the last entry, add to the position (up to
    # 3 entries, capped at 2× initial size).
    # Basket signals are added directly at their basket_size without tranche logic.
    positions: dict[str, dict[str, Any]] = {}
    for i, sig in enumerate(raw_signals):
        if i in excluded_indices:
            continue  # crowded out by basket selection
        ticker = sig["ticker"]
        is_basket = sig.get("in_basket", False)
        if is_basket:
            # Basket positions: fixed size, no tranche merging
            if ticker not in positions:
                positions[ticker] = {
                    **sig,
                    "entries": 1,
                    "avg_price": sig["market_price"],
                    "total_size": sig["basket_size"],
                    "last_edge": sig["edge"],
                }
        else:
            if ticker not in positions:
                positions[ticker] = {
                    **sig,
                    "entries": 1,
                    "avg_price": sig["market_price"],
                    "total_size": 1.0,
                    "last_edge": sig["edge"],
                }
            else:
                pos = positions[ticker]
                new_edge = sig["edge"]
                if (pos["entries"] < 3
                        and new_edge >= pos["last_edge"] + 0.02
                        and pos["total_size"] < 2.0):
                    add_size = min(1.0, 2.0 - pos["total_size"])
                    old_total = pos["total_size"]
                    new_total = old_total + add_size
                    pos["avg_price"] = (
                        pos["avg_price"] * old_total + sig["market_price"] * add_size
                    ) / new_total
                    pos["total_size"] = new_total
                    pos["entries"] += 1
                    pos["last_edge"] = new_edge

    # ── Compute PnL per position ──────────────────────────────────────────────
    trades: list[dict[str, Any]] = []
    for pos in positions.values():
        outcome = pos["outcome"]
        side = pos["side"]
        entry_price = pos["avg_price"]
        total_size = pos["total_size"]
        exchange = pos["exchange"]

        if exchange == "kalshi":
            fee_unit = 0.07 * entry_price * (1 - entry_price)
        elif exchange == "polymarket":
            fee_unit = 0.025 * entry_price * (1 - entry_price)
        else:
            fee_unit = 0.0

        # Convergence exit simulation (Change 2):
        # Marginal-edge trades (0.02 ≤ edge ≤ 0.05) exit at midpoint between
        # entry price and fair value; stronger edges hold to settlement.
        pos_edge = pos["edge"]
        fair_val = pos["fair_value"]
        used_convergence = False
        if _conv_edge_low <= pos_edge <= _conv_edge_high:
            exit_price = (entry_price + fair_val) / 2.0
            used_convergence = True
            if side == "YES":
                unit_pnl = exit_price - entry_price - fee_unit
            else:
                unit_pnl = (entry_price - exit_price) - fee_unit
        else:
            if side == "YES":
                unit_pnl = outcome - entry_price - fee_unit
            else:
                unit_pnl = (1 - outcome) - (1 - entry_price) - fee_unit

        # Kelly sizing for this trade
        if side == "NO":
            _kelly_p = 1.0 - pos["fair_value"]
            _kelly_price = 1.0 - entry_price
        else:
            _kelly_p = pos["fair_value"]
            _kelly_price = entry_price
        _kelly_odds = (1.0 - _kelly_price) / _kelly_price if _kelly_price > 0 else 1.0
        _kelly_f = max(0.0, (_kelly_p * _kelly_odds - (1.0 - _kelly_p)) / _kelly_odds) * 0.5
        _kelly_f = max(0.01, min(0.25, _kelly_f))
        _kelly_weighted_pnl = (unit_pnl * total_size) * _kelly_f

        trades.append({
            "city": pos["city"],
            "target_date": pos["target_date"],
            "exchange": exchange,
            "ticker": pos["ticker"],
            "market_type": pos["market_type"],
            "threshold_f": pos["threshold_f"],
            "market_price": entry_price,
            "fair_value": pos["fair_value"],
            "consensus_f": pos["consensus_f"],
            "actual_high_f": pos.get("actual_high_f"),
            "side": side,
            "edge": pos["edge"],
            "outcome": outcome,
            "pnl": unit_pnl * total_size,
            "fee": fee_unit * total_size,
            "brier": pos["brier"],
            "n_models": pos["n_models"],
            "mae_f": pos.get("mae_f"),
            "entries_count": pos["entries"],
            "total_size": total_size,
            "model_spread": pos.get("model_spread", 0.0),
            "in_basket": pos.get("in_basket", False),
            "used_convergence_exit": used_convergence,
            "kelly_weighted_pnl": _kelly_weighted_pnl,
        })

    _empty_tranche = {
        "multi_entry_count": 0, "total_tickers": 0,
        "avg_entries": 0.0, "reentry_pnl": 0.0, "single_pnl": 0.0,
    }
    _empty_basket = {
        "n_baskets_formed": n_baskets_formed, "basket_trade_count": 0,
        "non_basket_trade_count": 0, "avg_basket_position_size": 0.0,
        "basket_pnl": 0.0, "non_basket_pnl": 0.0,
    }
    _empty_conv = {"n_convergence_exits": 0, "conv_avg_pnl": 0.0, "hold_avg_pnl": 0.0}
    if not trades:
        return {"trades": [], "n_trades": 0, "total_pnl": 0.0,
                "win_rate": 0.0, "avg_brier": 0.25, "avg_edge": 0.0,
                "sharpe": 0.0, "per_city": {}, "per_exchange": {},
                "tranche_summary": _empty_tranche,
                "basket_summary": _empty_basket,
                "convergence_summary": _empty_conv,
                "avg_model_spread": 0.0,
                "kelly_weighted_pnl_1000": 0.0}

    total_pnl = sum(t["pnl"] for t in trades)
    win_rate = sum(1 for t in trades if t["pnl"] > 0) / len(trades)
    avg_brier = statistics.mean(t["brier"] for t in trades)
    avg_edge = statistics.mean(t["edge"] for t in trades)
    sharpe = _compute_sharpe(trades)
    total_fees = sum(t["fee"] for t in trades)
    kelly_weighted_pnl_1000 = sum(t["kelly_weighted_pnl"] for t in trades) * 1000.0

    # Per-city breakdown
    per_city: dict[str, dict[str, Any]] = {}
    for t in trades:
        c = t["city"]
        if c not in per_city:
            per_city[c] = {"pnl": 0.0, "trades": 0, "wins": 0, "mae_sum": 0.0, "mae_n": 0}
        per_city[c]["pnl"] += t["pnl"]
        per_city[c]["trades"] += 1
        if t["pnl"] > 0:
            per_city[c]["wins"] += 1
        if t.get("mae_f") is not None:
            per_city[c]["mae_sum"] += t["mae_f"]
            per_city[c]["mae_n"] += 1

    # Per-exchange breakdown
    per_exchange: dict[str, dict[str, Any]] = {}
    for t in trades:
        ex = t["exchange"]
        if ex not in per_exchange:
            per_exchange[ex] = {"pnl": 0.0, "trades": 0, "wins": 0, "fees": 0.0}
        per_exchange[ex]["pnl"] += t["pnl"]
        per_exchange[ex]["trades"] += 1
        per_exchange[ex]["fees"] += t["fee"]
        if t["pnl"] > 0:
            per_exchange[ex]["wins"] += 1

    # Per-side breakdown (YES vs NO)
    per_side: dict[str, dict[str, Any]] = {}
    for t in trades:
        s = t["side"]
        if s not in per_side:
            per_side[s] = {"pnl": 0.0, "trades": 0, "wins": 0}
        per_side[s]["pnl"] += t["pnl"]
        per_side[s]["trades"] += 1
        if t["pnl"] > 0:
            per_side[s]["wins"] += 1

    # Per-price-bucket breakdown
    def _price_bucket(p: float) -> str:
        if p < 0.15:
            return "0.00–0.15"
        if p < 0.35:
            return "0.15–0.35"
        if p < 0.65:
            return "0.35–0.65"
        return "0.65+"

    per_bucket: dict[str, dict[str, Any]] = {}
    for t in trades:
        b = _price_bucket(t["market_price"])
        if b not in per_bucket:
            per_bucket[b] = {"pnl": 0.0, "trades": 0, "wins": 0}
        per_bucket[b]["pnl"] += t["pnl"]
        per_bucket[b]["trades"] += 1
        if t["pnl"] > 0:
            per_bucket[b]["wins"] += 1

    # Per-market-type breakdown
    per_mtype: dict[str, dict[str, Any]] = {}
    for t in trades:
        mt = t.get("market_type", "above")
        if mt not in per_mtype:
            per_mtype[mt] = {"pnl": 0.0, "trades": 0, "wins": 0}
        per_mtype[mt]["pnl"] += t["pnl"]
        per_mtype[mt]["trades"] += 1
        if t["pnl"] > 0:
            per_mtype[mt]["wins"] += 1

    # Tranche summary
    multi_entry_trades = [t for t in trades if t.get("entries_count", 1) > 1]
    tranche_summary = {
        "multi_entry_count": len(multi_entry_trades),
        "total_tickers": len(trades),
        "avg_entries": sum(t.get("entries_count", 1) for t in trades) / len(trades),
        "reentry_pnl": sum(t["pnl"] for t in multi_entry_trades),
        "single_pnl": sum(t["pnl"] for t in trades if t.get("entries_count", 1) == 1),
    }

    # Basket summary (Change 1)
    basket_trades = [t for t in trades if t.get("in_basket", False)]
    non_basket_trades = [t for t in trades if not t.get("in_basket", False)]
    basket_summary = {
        "n_baskets_formed": n_baskets_formed,
        "basket_trade_count": len(basket_trades),
        "non_basket_trade_count": len(non_basket_trades),
        "avg_basket_position_size": (
            sum(t["total_size"] for t in basket_trades) / len(basket_trades)
            if basket_trades else 0.0
        ),
        "basket_pnl": sum(t["pnl"] for t in basket_trades),
        "non_basket_pnl": sum(t["pnl"] for t in non_basket_trades),
    }

    # Convergence exit summary (Change 2)
    conv_trades = [t for t in trades if t.get("used_convergence_exit", False)]
    hold_trades = [t for t in trades if not t.get("used_convergence_exit", False)]
    convergence_summary = {
        "n_convergence_exits": len(conv_trades),
        "conv_avg_pnl": (
            sum(t["pnl"] for t in conv_trades) / len(conv_trades) if conv_trades else 0.0
        ),
        "hold_avg_pnl": (
            sum(t["pnl"] for t in hold_trades) / len(hold_trades) if hold_trades else 0.0
        ),
    }

    # Avg model spread (Change 3)
    spreads = [t["model_spread"] for t in trades if t.get("model_spread") is not None]
    avg_model_spread = sum(spreads) / len(spreads) if spreads else 0.0

    return {
        "trades": trades,
        "n_trades": len(trades),
        "total_pnl": total_pnl,
        "win_rate": win_rate,
        "avg_brier": avg_brier,
        "avg_edge": avg_edge,
        "sharpe": sharpe,
        "total_fees": total_fees,
        "per_city": per_city,
        "per_exchange": per_exchange,
        "per_side": per_side,
        "per_bucket": per_bucket,
        "per_mtype": per_mtype,
        "tranche_summary": tranche_summary,
        "basket_summary": basket_summary,
        "convergence_summary": convergence_summary,
        "avg_model_spread": avg_model_spread,
        "kelly_weighted_pnl_1000": kelly_weighted_pnl_1000,
    }


def _compute_sharpe(trades: list[dict[str, Any]]) -> float:
    """Per-trade Sharpe ratio (information ratio style)."""
    if len(trades) < 2:
        return 0.0
    pnls = [t["pnl"] for t in trades]
    mean_pnl = statistics.mean(pnls)
    std_pnl = statistics.stdev(pnls)
    if std_pnl == 0:
        return 0.0
    # Annualize: assume ~365 markets/year, n_trades observed
    n = len(trades)
    return mean_pnl / std_pnl * math.sqrt(n)


def run_backtest(
    conn: sqlite3.Connection,
    params: Params = PARAMS,
    start: Optional[str] = None,
    end: Optional[str] = None,
    use_mc: bool = False,
) -> dict[str, Any]:
    records = _load_backtest_data(conn, start, end)
    return _run_backtest_on_data(records, params, conn=conn, use_mc=use_mc)


# ── Print helpers ─────────────────────────────────────────────────────────────

def _print_data_summary(conn: sqlite3.Connection, records: list[dict]) -> None:
    n_kalshi = sum(1 for r in records if r["exchange"] == "kalshi")
    n_poly = sum(1 for r in records if r["exchange"] == "polymarket")
    n_forecasts = sum(len(r["forecasts"]) for r in records)
    dates = [r["target_date"] for r in records]
    print(f"\nBacktest: {min(dates) if dates else '?'} to {max(dates) if dates else '?'}"
          f" (Kalshi + Polymarket)")
    print(f"Data: {n_kalshi} Kalshi markets, {n_poly} Polymarket markets, "
          f"{n_forecasts} forecasts")


def _print_results(results: dict[str, Any], params: Params) -> None:
    if not results or not results.get("n_trades"):
        print("[backtest] No trades generated.")
        return

    print(f"\nResults with current params "
          f"(base_std_f={params.base_std_f}, "
          f"min_edge={params.min_executable_edge}):")
    print(f"  Markets evaluated:    {results['n_trades']:,}")
    print(f"  Win rate:             {results['win_rate']:.1%}")
    print(f"  Total PnL:            ${results['total_pnl']:+.2f}")
    print(f"  Avg PnL/trade:        ${results['total_pnl'] / results['n_trades']:+.2f}")
    print(f"  Brier score:           {results['avg_brier']:.3f}")
    print(f"  Sharpe (normalized):   {results['sharpe']:.2f}")
    kw = results.get("kelly_weighted_pnl_1000", 0.0)
    print(f"  Kelly-weighted PnL ($1000 bankroll): ${kw:+.2f}")

    print(f"\nPer-city:")
    for city, s in sorted(results["per_city"].items()):
        wr = s["wins"] / s["trades"] if s["trades"] else 0
        mae = f"  MAE={s['mae_sum']/s['mae_n']:.1f}°F" if s["mae_n"] else ""
        print(f"  {city:4s}: {s['trades']:3d}t  {wr:.0%} win  ${s['pnl']:+.2f}{mae}")

    print(f"\nPer-exchange:")
    for ex, s in sorted(results["per_exchange"].items()):
        wr = s["wins"] / s["trades"] if s["trades"] else 0
        print(f"  {ex:12s}: {s['trades']:3d}t  {wr:.0%} win  ${s['pnl']:+.2f}"
              f"  (fees: ${s['fees']:.2f})")

    print(f"\nPer-side:")
    for side in ["YES", "NO"]:
        s = results.get("per_side", {}).get(side)
        if not s:
            continue
        wr = s["wins"] / s["trades"] if s["trades"] else 0
        avg = s["pnl"] / s["trades"] if s["trades"] else 0
        print(f"  {side:3s}: {s['trades']:3d}t  {wr:.0%} win  ${s['pnl']:+.2f}  avg ${avg:+.3f}/t")

    print(f"\nPer-price-bucket:")
    for bucket in ["0.00–0.15", "0.15–0.35", "0.35–0.65", "0.65+"]:
        s = results.get("per_bucket", {}).get(bucket)
        if not s:
            continue
        wr = s["wins"] / s["trades"] if s["trades"] else 0
        print(f"  {bucket:10s}: {s['trades']:3d}t  {wr:.0%} win  ${s['pnl']:+.2f}")

    print(f"\nPer-market-type:")
    for mtype, s in sorted(results.get("per_mtype", {}).items()):
        wr = s["wins"] / s["trades"] if s["trades"] else 0
        print(f"  {mtype:8s}: {s['trades']:3d}t  {wr:.0%} win  ${s['pnl']:+.2f}")

    ts = results.get("tranche_summary", {})
    if ts and ts.get("total_tickers", 0) > 0:
        print(f"\nTicker tranche summary:")
        print(f"  Total tickers traded:   {ts['total_tickers']}")
        print(f"  Multi-entry tickers:    {ts['multi_entry_count']}")
        print(f"  Avg entries/ticker:     {ts['avg_entries']:.2f}")
        print(f"  PnL single-entry:       ${ts['single_pnl']:+.2f}")
        print(f"  PnL re-entry:           ${ts['reentry_pnl']:+.2f}")

    bs = results.get("basket_summary", {})
    if bs:
        print(f"\nBand-surface basket summary (Change 1):")
        print(f"  Baskets formed:         {bs['n_baskets_formed']}")
        print(f"  Basket positions:       {bs['basket_trade_count']}")
        print(f"  Non-basket positions:   {bs['non_basket_trade_count']}")
        if bs["basket_trade_count"]:
            print(f"  Avg basket pos size:    {bs['avg_basket_position_size']:.3f}")
            print(f"  Basket PnL:             ${bs['basket_pnl']:+.2f}")
            print(f"  Non-basket PnL:         ${bs['non_basket_pnl']:+.2f}")

    cs = results.get("convergence_summary", {})
    if cs:
        print(f"\nConvergence exit summary (Change 2):")
        print(f"  Convergence exits:      {cs['n_convergence_exits']}")
        n_hold = results["n_trades"] - cs["n_convergence_exits"]
        print(f"  Hold-to-settlement:     {n_hold}")
        if cs["n_convergence_exits"]:
            print(f"  Conv exit avg PnL:      ${cs['conv_avg_pnl']:+.4f}/t")
        print(f"  Hold avg PnL:           ${cs['hold_avg_pnl']:+.4f}/t")

    avg_spread = results.get("avg_model_spread")
    if avg_spread is not None:
        print(f"\nForecast disagreement (Change 3):")
        print(f"  Avg model spread:       {avg_spread:.2f}°F")


# ── Sweep mode ────────────────────────────────────────────────────────────────

def _store_sweep_experiment(
    conn: sqlite3.Connection,
    param_name: str,
    param_value: float,
    result: dict,
    baseline_result: dict,
) -> None:
    exp_id = str(uuid.uuid4())[:8]
    desc = f"sweep:{param_name}={param_value:.3f}"
    improvement_pct = 0.0
    if baseline_result.get("avg_brier", 0.25) > 0:
        improvement_pct = (
            (baseline_result["avg_brier"] - result.get("avg_brier", 0.25))
            / baseline_result["avg_brier"] * 100
        )
    params_data = {
        param_name: param_value,
        "_result_pnl": result.get("total_pnl", 0.0),
        "_result_sharpe": result.get("sharpe", 0.0),
        "_result_brier": result.get("avg_brier", 0.25),
        "_result_trades": result.get("n_trades", 0),
        "_result_win_rate": result.get("win_rate", 0.0),
    }
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn.execute(
            """INSERT OR IGNORE INTO experiments
               (id, description, params_json, baseline_brier, candidate_brier,
                improvement_pct, trade_count, status, created_at, completed_at)
               VALUES (?,?,?,?,?,?,?,'completed',?,?)""",
            (
                exp_id, desc, json.dumps(params_data),
                baseline_result.get("avg_brier", 0.25),
                result.get("avg_brier", 0.25),
                improvement_pct,
                result.get("n_trades", 0),
                now, now,
            ),
        )
        conn.commit()
    except Exception as exc:
        print(f"  [warn] failed to store sweep result: {exc}")


def _run_sweep(
    conn: sqlite3.Connection,
    var_name: Optional[str] = None,
) -> dict[str, dict[str, Any]]:
    """
    Run parameter sweep. If var_name is given, only sweep that variable.
    Returns dict mapping variable names to their sweep results.
    """
    records = _load_backtest_data(conn)
    if not records:
        print("[sweep] No backtest data found. Run scripts/backfill.py first.")
        return {}

    vars_to_sweep = {var_name: _SWEEP_VARS[var_name]} if var_name else _SWEEP_VARS

    # Baseline with current params
    baseline_result = _run_backtest_on_data(records, PARAMS, conn=conn)

    sweep_results: dict[str, dict[str, Any]] = {}

    for pname, values in vars_to_sweep.items():
        print(f"\n{'='*60}")
        print(f"Sweeping {pname}  (current={getattr(PARAMS, pname, '?')})")
        print(f"{'='*60}")
        print(f"{'value':>8}  {'trades':>7}  {'win%':>6}  {'pnl':>10}  "
              f"{'brier':>8}  {'sharpe':>8}")
        print("-" * 60)

        best_val = None
        best_pnl = float("-inf")
        results_for_var: list[tuple[float, dict]] = []

        for val in values:
            p = replace(PARAMS, **{pname: val})
            r = _run_backtest_on_data(records, p, conn=conn)
            results_for_var.append((val, r))
            _store_sweep_experiment(conn, pname, val, r, baseline_result)

            current_marker = " ← current" if abs(val - getattr(PARAMS, pname, -999)) < 1e-6 else ""
            if r["n_trades"] > 0:
                print(f"{val:>8.3f}  {r['n_trades']:>7d}  "
                      f"{r['win_rate']:>6.1%}  {r['total_pnl']:>+10.2f}  "
                      f"{r['avg_brier']:>8.3f}  {r['sharpe']:>8.2f}"
                      f"{current_marker}")
                if r["total_pnl"] > best_pnl:
                    best_pnl = r["total_pnl"]
                    best_val = val
            else:
                print(f"{val:>8.3f}  (no trades){current_marker}")

        current_val = getattr(PARAMS, pname, None)
        current_pnl = baseline_result.get("total_pnl", 0.0)
        potential = best_pnl - current_pnl if best_val is not None else 0.0
        pnl_range = (
            max(r["total_pnl"] for _, r in results_for_var if r["n_trades"] > 0) -
            min(r["total_pnl"] for _, r in results_for_var if r["n_trades"] > 0)
        ) if results_for_var else 0.0

        print(f"  BEST: {best_val}  CURRENT: {current_val}  "
              f"POTENTIAL: {potential:+.2f}  RANGE: {pnl_range:.2f}")

        sweep_results[pname] = {
            "best_val": best_val,
            "current_val": current_val,
            "potential_gain": potential,
            "pnl_range": pnl_range,
            "results": results_for_var,
        }

    # Variable importance ranking
    if len(sweep_results) > 1:
        print(f"\n{'='*60}")
        print("=== VARIABLE IMPORTANCE (sorted by PnL range) ===")
        print(f"{'='*60}")
        sorted_vars = sorted(
            sweep_results.items(), key=lambda x: x[1]["pnl_range"], reverse=True
        )
        for i, (pname, info) in enumerate(sorted_vars, 1):
            print(f"#{i} {pname}  (PnL range: ${info['pnl_range']:.2f})")

        print(f"\n=== RECOMMENDED CHANGES ===")
        for pname, info in sorted_vars:
            current = info["current_val"]
            best = info["best_val"]
            gain = info["potential_gain"]
            if best is not None and best != current and gain > 1.0:
                print(f"  {pname}: {current} → {best} (estimated {gain:+.2f})")
            else:
                print(f"  No change needed for: {pname} (already near optimal)")

    return sweep_results


# ── Walk-forward for optimize ─────────────────────────────────────────────────

def _walk_forward_sharpe(
    records: list[dict[str, Any]],
    params: Params,
    n_windows: int = 5,
    conn: Any = None,
) -> float:
    """
    Walk-forward Sharpe: split records by date, evaluate Sharpe on each window.
    Returns mean Sharpe across windows (0 if insufficient data).
    """
    if len(records) < n_windows * 5:  # need at least 5 trades per window
        return 0.0

    window_size = len(records) // n_windows
    sharpes: list[float] = []

    for i in range(n_windows):
        window = records[i * window_size: (i + 1) * window_size]
        result = _run_backtest_on_data(window, params, conn=conn, use_mc=False)
        if result["n_trades"] >= 2:
            sharpes.append(result["sharpe"])

    return sum(sharpes) / len(sharpes) if sharpes else 0.0


# ── Optimize mode ─────────────────────────────────────────────────────────────

def _run_optimize(
    conn: sqlite3.Connection,
    max_evals: int = 200,
    n_windows: int = 5,
) -> Optional[dict[str, float]]:
    """
    Use differential evolution to maximize walk-forward Sharpe.
    Runs sweep first to identify the top 5 variables by PnL range.
    Returns best params dict.
    """
    records = _load_backtest_data(conn)
    if not records:
        print("[optimize] No backtest data. Run scripts/backfill.py first.")
        return None

    # Step 1: Quick sweep to rank variables by impact
    print("[optimize] Step 1: Ranking variables by PnL impact...")
    sweep = _run_sweep(conn)
    top_vars = sorted(
        [(k, v["pnl_range"]) for k, v in sweep.items()],
        key=lambda x: x[1], reverse=True,
    )[:5]
    opt_var_names = [k for k, _ in top_vars]
    print(f"[optimize] Top variables: {opt_var_names}")

    # Step 2: Build bounds list for DE
    bounds = [_OPT_BOUNDS[k] for k in opt_var_names]

    # Step 3: Baseline
    baseline_result = _run_backtest_on_data(records, PARAMS, conn=conn)
    baseline_sharpe = _walk_forward_sharpe(records, PARAMS, n_windows, conn=conn)

    # Step 4: Differential evolution
    eval_count = 0
    t0 = time.time()

    def objective(x: list[float]) -> float:
        nonlocal eval_count
        eval_count += 1
        kwargs = {k: float(v) for k, v in zip(opt_var_names, x)}
        try:
            p = replace(PARAMS, **kwargs)
        except Exception:
            return 999.0
        sharpe = _walk_forward_sharpe(records, p, n_windows, conn=conn)
        return -sharpe  # minimize negative Sharpe = maximize Sharpe

    try:
        from scipy.optimize import differential_evolution
        # popsize * len(bounds) = initial population
        popsize = max(5, max_evals // (len(bounds) * 10))
        maxiter = max(10, max_evals // (popsize * len(bounds)))
        result = differential_evolution(
            objective, bounds=bounds,
            maxiter=maxiter, popsize=popsize,
            seed=42, tol=0.001, polish=True, workers=1,
        )
        best_x = result.x
        converged = result.success
    except ImportError:
        # Fallback: random grid search
        print("[optimize] scipy not available, using random grid search")
        best_score = float("inf")
        best_x_list = [(lo + hi) / 2 for lo, hi in bounds]
        import random
        rng = random.Random(42)
        for _ in range(max_evals):
            x = [rng.uniform(lo, hi) for lo, hi in bounds]
            score = objective(x)
            if score < best_score:
                best_score = score
                best_x_list = x
        best_x = best_x_list
        converged = False

    best_params_dict = {k: float(v) for k, v in zip(opt_var_names, best_x)}
    best_params = replace(PARAMS, **best_params_dict)
    opt_result = _run_backtest_on_data(records, best_params, conn=conn)
    opt_sharpe = _walk_forward_sharpe(records, best_params, n_windows, conn=conn)

    elapsed = time.time() - t0

    print(f"\n{'='*60}")
    print(f"=== OPTIMIZATION RESULT ===")
    print(f"{'='*60}")
    print(f"Evaluations: {eval_count} (walk-forward, {n_windows} windows each)")
    print(f"Time: {elapsed:.1f}s")
    print(f"\nOptimal params found:")
    for k, v in best_params_dict.items():
        current = getattr(PARAMS, k)
        marker = " (unchanged)" if abs(v - current) < 1e-4 else f"  (was {current})"
        print(f"  {k:<28} {v:.4f}{marker}")

    br = baseline_result
    or_ = opt_result
    print(f"\nWalk-forward results:")
    print(f"  Baseline:   Brier={br['avg_brier']:.3f}  PnL=${br['total_pnl']:+.2f}  "
          f"Win={br['win_rate']:.1%}  Sharpe={baseline_sharpe:.2f}")
    print(f"  Optimized:  Brier={or_['avg_brier']:.3f}  PnL=${or_['total_pnl']:+.2f}  "
          f"Win={or_['win_rate']:.1%}  Sharpe={opt_sharpe:.2f}")
    if br["avg_brier"] > 0 and br["total_pnl"] != 0:
        brier_chg = (br["avg_brier"] - or_["avg_brier"]) / br["avg_brier"] * 100
        pnl_chg = (or_["total_pnl"] - br["total_pnl"]) / abs(br["total_pnl"]) * 100
        print(f"  Improvement: Brier {brier_chg:+.1f}%   PnL {pnl_chg:+.1f}%")

    print(f"\nApply these params? Run: python3 scripts/backtest.py --apply-optimized")

    # Store in experiments table
    exp_id = str(uuid.uuid4())[:8]
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn.execute(
            """INSERT OR IGNORE INTO experiments
               (id, description, params_json, baseline_brier, candidate_brier,
                improvement_pct, trade_count, status, created_at, completed_at)
               VALUES (?,?,?,?,?,?,?,'completed',?,?)""",
            (
                exp_id, "optimize:de",
                json.dumps(best_params_dict),
                br.get("avg_brier", 0.25),
                or_.get("avg_brier", 0.25),
                (br.get("avg_brier", 0.25) - or_.get("avg_brier", 0.25)) / max(br.get("avg_brier", 0.25), 1e-9) * 100,
                or_.get("n_trades", 0),
                now, now,
            ),
        )
        conn.commit()
    except Exception:
        pass

    # Store for --apply-optimized
    _save_pending_optimized(best_params_dict)
    return best_params_dict


def _save_pending_optimized(params_dict: dict[str, float]) -> None:
    path = Path(__file__).parent.parent / "data" / "pending_optimized_params.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(params_dict, f, indent=2)


def _apply_optimized(conn: sqlite3.Connection) -> None:
    """Store pending optimized params into promoted_params table."""
    path = Path(__file__).parent.parent / "data" / "pending_optimized_params.json"
    if not path.exists():
        print("[apply] No pending optimized params. Run --optimize first.")
        return

    with open(path) as f:
        params_dict = json.load(f)

    now = datetime.now(timezone.utc).isoformat()
    for key, value in params_dict.items():
        if hasattr(PARAMS, key):
            conn.execute(
                """INSERT OR REPLACE INTO promoted_params
                   (key, value, source_exp, promoted_at)
                   VALUES (?, ?, ?, ?)""",
                (key, float(value), "backtest:optimize", now),
            )
    conn.commit()
    print(f"[apply] Promoted {len(params_dict)} params to promoted_params table:")
    for k, v in params_dict.items():
        print(f"  {k}: {v:.4f}")


# ── main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest strategy over real exchange data")
    parser.add_argument("--start", default=None, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="End date YYYY-MM-DD")
    parser.add_argument("--sweep", nargs="?", const=True, metavar="VAR",
                        help="Sweep all variables (or one specific variable)")
    parser.add_argument("--optimize", action="store_true",
                        help="Run DE optimization over top variables")
    parser.add_argument("--max-evals", type=int, default=200,
                        help="Max DE evaluations (default 200, use 50 for quick test)")
    parser.add_argument("--apply-optimized", action="store_true",
                        help="Apply pending optimized params to promoted_params table")
    args = parser.parse_args()

    conn = _get_conn()

    if args.apply_optimized:
        _apply_optimized(conn)
        conn.close()
        return

    if args.sweep is not None:
        var_name = args.sweep if isinstance(args.sweep, str) else None
        if var_name and var_name not in _SWEEP_VARS:
            print(f"[sweep] Unknown variable '{var_name}'. "
                  f"Valid: {list(_SWEEP_VARS.keys())}")
            conn.close()
            return
        _run_sweep(conn, var_name)
        conn.close()
        return

    if args.optimize:
        _run_optimize(conn, max_evals=args.max_evals)
        conn.close()
        return

    # Standard backtest
    records = _load_backtest_data(conn, args.start, args.end)
    if not records:
        print("[backtest] No data found. Run scripts/backfill.py first.")
        conn.close()
        return

    _print_data_summary(conn, records)
    results = _run_backtest_on_data(records, PARAMS, conn=conn)
    _print_results(results, PARAMS)

    # Walk-forward split: first half vs second half by target_date
    sorted_dates = sorted(set(r["target_date"] for r in records))
    if len(sorted_dates) >= 4:
        mid_date = sorted_dates[len(sorted_dates) // 2]
        first_half = [r for r in records if r["target_date"] < mid_date]
        second_half = [r for r in records if r["target_date"] >= mid_date]
        r1 = _run_backtest_on_data(first_half, PARAMS, conn=conn)
        r2 = _run_backtest_on_data(second_half, PARAMS, conn=conn)
        d1_min = min(r["target_date"] for r in first_half)
        d1_max = max(r["target_date"] for r in first_half)
        d2_min = min(r["target_date"] for r in second_half)
        d2_max = max(r["target_date"] for r in second_half)
        print(f"\nWalk-forward split:")
        if r1["n_trades"]:
            print(f"  First half  ({d1_min} to {d1_max}): "
                  f"{r1['n_trades']}t  {r1['win_rate']:.0%} win  ${r1['total_pnl']:+.2f}")
        else:
            print(f"  First half  ({d1_min} to {d1_max}): no trades")
        if r2["n_trades"]:
            print(f"  Second half ({d2_min} to {d2_max}): "
                  f"{r2['n_trades']}t  {r2['win_rate']:.0%} win  ${r2['total_pnl']:+.2f}")
        else:
            print(f"  Second half ({d2_min} to {d2_max}): no trades")

    conn.close()


if __name__ == "__main__":
    main()
