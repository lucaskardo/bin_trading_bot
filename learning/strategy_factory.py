"""
Strategy Factory — discovers trading patterns from historical trade data.

Mines the positions table for feature pairs that strongly predict wins.
Discovered patterns are logged to data/discovered_patterns.jsonl for
human review and the Karpathy feedback loop. Nothing is auto-implemented.

Usage::

    python3 -m learning.strategy_factory --db data/paper_bot.db
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

_DEFAULT_OUTPUT = Path(__file__).parent.parent / "data" / "discovered_patterns.jsonl"

# Minimum number of trades for a pattern to be reported
_MIN_TRADES = 20
# Minimum win rate for a pattern to qualify
_MIN_WIN_RATE = 0.85
# Minimum improvement over unconditional baseline to qualify
_MIN_IMPROVEMENT = 0.10


def _load_trades(conn) -> List[Dict[str, Any]]:
    """Load all settled trades enriched with position metadata."""
    try:
        rows = conn.execute(
            """
            SELECT
                p.id,
                p.city,
                p.market_type,
                p.side,
                p.lead_hours_at_entry       AS lead_hours,
                p.edge_at_entry             AS edge,
                p.n_models_agreeing         AS n_models,
                p.model_spread_f            AS model_spread,
                p.distance_to_threshold_f   AS threshold_distance,
                strftime('%w', p.opened_at) AS day_of_week,
                strftime('%H', p.opened_at) AS hour_of_day,
                p.status
            FROM positions p
            WHERE p.status IN ('WON', 'LOST')
              AND (p.source_env IN ('paper', 'live') OR p.source_env IS NULL)
              AND NOT EXISTS (
                  SELECT 1 FROM sidecar_stages ss
                  WHERE ss.name = p.strategy_name
                    AND ss.quarantine_start_at IS NOT NULL
                    AND p.opened_at < ss.quarantine_start_at
              )
            """
        ).fetchall()
    except Exception as e:
        log.debug("strategy_factory._load_trades failed: %s", e)
        return []

    trades = []
    for row in rows:
        t: Dict[str, Any] = dict(row) if hasattr(row, "keys") else {
            "id": row[0],
            "city": row[1],
            "market_type": row[2],
            "side": row[3],
            "lead_hours": row[4],
            "edge": row[5],
            "n_models": row[6],
            "model_spread": row[7],
            "threshold_distance": row[8],
            "day_of_week": row[9],
            "hour_of_day": row[10],
            "status": row[11],
        }
        t["won"] = 1 if t["status"] == "WON" else 0
        trades.append(t)
    return trades


def _bucketize(trades: List[Dict]) -> List[Dict]:
    """Convert continuous features to categorical buckets for pattern mining."""
    result = []
    for t in trades:
        b = dict(t)
        # Lead hours buckets
        lead = t.get("lead_hours") or 0.0
        if lead < 6:
            b["lead_bucket"] = "<6h"
        elif lead < 12:
            b["lead_bucket"] = "6-12h"
        elif lead < 24:
            b["lead_bucket"] = "12-24h"
        elif lead < 48:
            b["lead_bucket"] = "24-48h"
        else:
            b["lead_bucket"] = "48h+"

        # Edge buckets
        edge = t.get("edge") or 0.0
        if edge < 0.05:
            b["edge_bucket"] = "<5%"
        elif edge < 0.10:
            b["edge_bucket"] = "5-10%"
        elif edge < 0.20:
            b["edge_bucket"] = "10-20%"
        else:
            b["edge_bucket"] = "20%+"

        # Model spread buckets
        spread = t.get("model_spread") or 0.0
        if spread < 2:
            b["spread_bucket"] = "<2F"
        elif spread < 4:
            b["spread_bucket"] = "2-4F"
        elif spread < 6:
            b["spread_bucket"] = "4-6F"
        else:
            b["spread_bucket"] = ">6F"

        # n_models bucket
        n = t.get("n_models") or 0
        b["n_models_bucket"] = f"{n}_models" if n else "unknown_models"

        result.append(b)
    return result


def _compute_baseline_win_rate(trades: List[Dict]) -> float:
    """Unconditional win rate across all trades."""
    if not trades:
        return 0.0
    return sum(t["won"] for t in trades) / len(trades)


def _pattern_scan(
    trades: List[Dict],
    feature_keys: List[str],
    baseline: float,
) -> List[Dict[str, Any]]:
    """
    For each pair of feature values, compute win rate when both conditions hold.
    Filters by _MIN_TRADES, _MIN_WIN_RATE, and _MIN_IMPROVEMENT over baseline.
    """
    from itertools import combinations

    discoveries: List[Dict[str, Any]] = []

    for f1, f2 in combinations(feature_keys, 2):
        # Build index of (v1, v2) → list of trades
        buckets: Dict[Tuple, List[Dict]] = {}
        for t in trades:
            v1 = t.get(f1)
            v2 = t.get(f2)
            if v1 is None or v2 is None:
                continue
            key = (f1, str(v1), f2, str(v2))
            buckets.setdefault(key, []).append(t)

        for (feat1, val1, feat2, val2), group in buckets.items():
            n = len(group)
            if n < _MIN_TRADES:
                continue
            win_rate = sum(t["won"] for t in group) / n
            if win_rate < _MIN_WIN_RATE:
                continue
            improvement = win_rate - baseline
            if improvement < _MIN_IMPROVEMENT:
                continue

            discoveries.append({
                "features": {feat1: val1, feat2: val2},
                "win_rate": round(win_rate, 4),
                "n": n,
                "vs_baseline": round(improvement, 4),
                "suggested_action": (
                    f"increase Kelly when {feat1}={val1} AND {feat2}={val2}"
                ),
            })

    # Sort by win_rate descending
    discoveries.sort(key=lambda x: x["win_rate"], reverse=True)
    return discoveries


def discover_patterns(
    conn,
    output_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """
    Main entry point: mine trades, find patterns, write to JSONL.

    Returns the list of discovered pattern dicts.
    """
    trades = _load_trades(conn)
    if not trades:
        log.info("[strategy_factory] no settled trades available")
        return []

    trades = _bucketize(trades)
    baseline = _compute_baseline_win_rate(trades)
    log.info(
        "[strategy_factory] %d settled trades, baseline win_rate=%.3f",
        len(trades),
        baseline,
    )

    feature_keys = [
        "city",
        "market_type",
        "side",
        "lead_bucket",
        "edge_bucket",
        "spread_bucket",
        "n_models_bucket",
        "day_of_week",
    ]

    patterns = _pattern_scan(trades, feature_keys, baseline)
    log.info("[strategy_factory] discovered %d patterns", len(patterns))

    if patterns:
        out = Path(output_path) if output_path else _DEFAULT_OUTPUT
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("a") as f:
            for p in patterns:
                line = {
                    "discovered_at": datetime.now(timezone.utc).isoformat(),
                    **p,
                }
                f.write(json.dumps(line) + "\n")

    return patterns


# ------------------------------------------------------------------ #
# CLI                                                                  #
# ------------------------------------------------------------------ #

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Discover trading patterns from data.")
    parser.add_argument("--db", default="data/paper_bot.db", help="Path to SQLite DB")
    parser.add_argument(
        "--output",
        default=str(_DEFAULT_OUTPUT),
        help="Path to output JSONL",
    )
    args = parser.parse_args()

    from state.db import init_db as _init_db
    conn = _init_db(Path(args.db))
    patterns = discover_patterns(conn, output_path=args.output)
    print(f"Discovered {len(patterns)} patterns → {args.output}")
    for p in patterns[:10]:
        print(
            f"  {p['features']}  win_rate={p['win_rate']:.2%}  n={p['n']}  "
            f"vs_baseline=+{p['vs_baseline']:.2%}"
        )
