"""
Continuous parameter optimizer — learns from paper trade data.

Runs every N hours (default 6), checks if paper_bot.db has new settled trades
since the last run, and if so runs a focused parameter sweep on that data.
Results are logged to data/optimizer_recommendations.jsonl for human review.

Does NOT auto-apply changes — all recommendations require human approval.

Usage:
    python3 scripts/continuous_optimizer.py              # one-shot check + sweep
    python3 scripts/continuous_optimizer.py --loop       # run every 6h
    python3 scripts/continuous_optimizer.py --interval 2 # run every 2h
    python3 scripts/continuous_optimizer.py --show       # print recent recommendations

The sweep focuses on the parameters with the highest Exp 2 impact:
  - max_kelly_fraction    (strongest signal: +52.6% PnL at 0.25)
  - bracket_distance_min_f (Sharpe 16→21 at 3.0)
  - min_executable_edge   (Sharpe-optimal at 0.05)
  - temp_scaling_T        (optimal at 1.5)
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from dataclasses import replace as _replace, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.params import PARAMS, Params

# ── Paths ──────────────────────────────────────────────────────────────────────
_ROOT = Path(__file__).parent.parent
_PAPER_DB = _ROOT / "data" / "paper_bot.db"
_RECS_FILE = _ROOT / "data" / "optimizer_recommendations.jsonl"
_STATE_FILE = _ROOT / "data" / "optimizer_state.json"

# Params to sweep — ordered by expected impact
_SWEEP_PARAMS: dict[str, list[float]] = {
    "max_kelly_fraction":       [0.15, 0.20, 0.25, 0.30],
    "bracket_distance_min_f":   [2.0, 2.5, 3.0, 3.5, 4.0],
    "min_executable_edge":      [0.025, 0.04, 0.05, 0.06, 0.08],
    "temp_scaling_T":           [1.2, 1.5, 1.8],
}

_MIN_NEW_SETTLEMENTS = 10   # skip sweep if fewer new settled trades since last run


def _ts() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── State persistence ─────────────────────────────────────────────────────────

def _load_state() -> dict:
    if _STATE_FILE.exists():
        try:
            return json.loads(_STATE_FILE.read_text())
        except Exception:
            pass
    return {"last_settlement_count": 0, "last_run_at": None}


def _save_state(state: dict) -> None:
    _STATE_FILE.write_text(json.dumps(state, indent=2))


# ── Data loading ──────────────────────────────────────────────────────────────

def _get_paper_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_PAPER_DB))
    conn.row_factory = sqlite3.Row
    return conn


def _count_settlements(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM positions WHERE status IN ('WON','LOST')"
    ).fetchone()[0]


def _load_settled_trades(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Load all WON/LOST positions with enough metadata for a mini sweep."""
    rows = conn.execute(
        """SELECT city, target_date, entry_price, realized_pnl, size_usd,
                  side, market_type, high_f, low_f, status,
                  entry_fair_value, entry_edge, entry_kelly_fraction
           FROM positions
           WHERE status IN ('WON', 'LOST')
           ORDER BY updated_at DESC"""
    ).fetchall()
    return [dict(r) for r in rows]


# ── Mini sweep ────────────────────────────────────────────────────────────────

def _simulate_pnl(trades: list[dict], params: Params) -> dict[str, float]:
    """
    Simulate PnL on settled trades using given params.

    This is a fast approximation:
    - Win rate stays fixed (param changes don't change outcomes, only sizes)
    - Kelly fraction changes trade sizes
    - Bracket filter changes which trades are included

    Returns {"total_pnl": float, "win_rate": float, "n_trades": int, "sharpe": float}
    """
    import statistics

    pnls: list[float] = []
    for t in trades:
        # Bracket filter: skip if entry_fair_value is close to 0.5
        # (proxy: |FV - 0.5| < bracket_distance_min_f / 100, using price units)
        fv = t.get("entry_fair_value")
        if fv is not None and params.bracket_distance_min_f > 0:
            # threshold_distance in FV space is roughly bracket_distance / 10 for temp markets
            # Use the recorded entry_edge as proxy for "distance from consensus"
            edge = t.get("entry_edge") or 0.0
            if abs(edge) < params.min_executable_edge:
                continue  # would be filtered by edge threshold

        # Kelly-scaled PnL
        orig_kelly = t.get("entry_kelly_fraction") or 0.15
        orig_size = t.get("size_usd") or 0.0
        if orig_kelly > 0 and orig_size > 0:
            new_kelly = min(params.max_kelly_fraction, orig_kelly * (params.max_kelly_fraction / 0.15))
            scale = new_kelly / orig_kelly
        else:
            scale = 1.0
        scale = max(0.1, min(4.0, scale))  # guard against extreme scaling

        pnl = (t.get("realized_pnl") or 0.0) * scale
        pnls.append(pnl)

    if not pnls:
        return {"total_pnl": 0.0, "win_rate": 0.0, "n_trades": 0, "sharpe": 0.0}

    total_pnl = sum(pnls)
    wins = sum(1 for p in pnls if p > 0)
    win_rate = wins / len(pnls)
    try:
        std = statistics.stdev(pnls) if len(pnls) > 1 else 1.0
        sharpe = (sum(pnls) / len(pnls)) / std if std > 0 else 0.0
    except Exception:
        sharpe = 0.0

    return {
        "total_pnl": round(total_pnl, 2),
        "win_rate": round(win_rate, 4),
        "n_trades": len(pnls),
        "sharpe": round(sharpe, 4),
    }


def run_sweep(trades: list[dict]) -> list[dict[str, Any]]:
    """Run the parameter sweep and return recommendations sorted by Sharpe."""
    baseline = _simulate_pnl(trades, PARAMS)
    results: list[dict] = []

    for param_name, values in _SWEEP_PARAMS.items():
        for val in values:
            try:
                candidate = _replace(PARAMS, **{param_name: val})
            except TypeError:
                continue
            metrics = _simulate_pnl(trades, candidate)
            pnl_delta = metrics["total_pnl"] - baseline["total_pnl"]
            sharpe_delta = metrics["sharpe"] - baseline["sharpe"]
            results.append({
                "param": param_name,
                "value": val,
                "current_value": getattr(PARAMS, param_name),
                "n_trades": metrics["n_trades"],
                "total_pnl": metrics["total_pnl"],
                "win_rate": metrics["win_rate"],
                "sharpe": metrics["sharpe"],
                "pnl_delta_vs_baseline": round(pnl_delta, 2),
                "sharpe_delta_vs_baseline": round(sharpe_delta, 4),
            })

    # Sort by Sharpe descending
    results.sort(key=lambda r: r["sharpe"], reverse=True)
    return results


# ── Recommendations output ────────────────────────────────────────────────────

def _write_recommendation(
    sweep_results: list[dict],
    baseline: dict,
    n_trades: int,
) -> None:
    """Append recommendation to the JSONL log."""
    _RECS_FILE.parent.mkdir(parents=True, exist_ok=True)
    top5 = sweep_results[:5]

    rec = {
        "timestamp": _ts(),
        "n_settled_trades": n_trades,
        "baseline": baseline,
        "top_5_candidates": top5,
        "top_recommendation": top5[0] if top5 else None,
        "note": "DO NOT AUTO-APPLY — human review required before changing live params",
    }

    with open(_RECS_FILE, "a") as f:
        f.write(json.dumps(rec) + "\n")


def _print_recent(n: int = 5) -> None:
    """Print the last N recommendations."""
    if not _RECS_FILE.exists():
        print("[optimizer] No recommendations yet.")
        return
    lines = _RECS_FILE.read_text().strip().splitlines()
    recent = lines[-n:]
    print(f"\n{'='*65}")
    print(f"LAST {len(recent)} OPTIMIZER RECOMMENDATION(S)")
    print(f"{'='*65}")
    for line in recent:
        try:
            rec = json.loads(line)
            print(f"\n[{rec['timestamp']}]  n_trades={rec['n_settled_trades']}")
            bl = rec.get("baseline", {})
            print(f"  baseline: pnl={bl.get('total_pnl', 'n/a')}  sharpe={bl.get('sharpe', 'n/a')}  wr={bl.get('win_rate', 'n/a')}")
            top = rec.get("top_recommendation")
            if top:
                print(
                    f"  top rec:  {top['param']}={top['value']} "
                    f"(curr={top['current_value']})  "
                    f"pnl={top['total_pnl']}  sharpe={top['sharpe']}  "
                    f"Δpnl={top['pnl_delta_vs_baseline']:+.2f}  "
                    f"Δsharpe={top['sharpe_delta_vs_baseline']:+.4f}"
                )
        except Exception:
            print(f"  [parse error]: {line[:80]}")


# ── Main loop ─────────────────────────────────────────────────────────────────

def run_once() -> bool:
    """Run one optimization pass. Return True if sweep was performed."""
    if not _PAPER_DB.exists():
        print(f"[optimizer] {_PAPER_DB} not found — skipping")
        return False

    state = _load_state()
    prev_count = state.get("last_settlement_count", 0)

    conn = _get_paper_conn()
    current_count = _count_settlements(conn)
    new_settlements = current_count - prev_count

    print(f"[optimizer] Settled trades: {current_count} total, {new_settlements} new since last run")

    if new_settlements < _MIN_NEW_SETTLEMENTS:
        print(f"[optimizer] Fewer than {_MIN_NEW_SETTLEMENTS} new settlements — skipping sweep")
        conn.close()
        return False

    trades = _load_settled_trades(conn)
    conn.close()

    print(f"[optimizer] Sweeping {len(_SWEEP_PARAMS)} params × values on {len(trades)} trades...")
    baseline_params = PARAMS
    baseline = _simulate_pnl(trades, baseline_params)
    print(
        f"[optimizer] Baseline: pnl={baseline['total_pnl']}  "
        f"sharpe={baseline['sharpe']}  wr={baseline['win_rate']:.1%}  "
        f"n={baseline['n_trades']}"
    )

    results = run_sweep(trades)

    if results:
        top = results[0]
        print(
            f"[optimizer] Top candidate: {top['param']}={top['value']} "
            f"(curr={top['current_value']})  "
            f"sharpe={top['sharpe']} ({top['sharpe_delta_vs_baseline']:+.4f})  "
            f"pnl={top['total_pnl']} ({top['pnl_delta_vs_baseline']:+.2f})"
        )
        print(f"[optimizer] Recommendation written → {_RECS_FILE}")

    _write_recommendation(results, baseline, len(trades))

    state["last_settlement_count"] = current_count
    state["last_run_at"] = _ts()
    _save_state(state)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Continuous paper-data parameter optimizer")
    parser.add_argument("--loop", action="store_true", help="Run every N hours indefinitely")
    parser.add_argument("--interval", type=float, default=6.0,
                        help="Hours between runs (default: 6)")
    parser.add_argument("--show", action="store_true",
                        help="Print last 5 recommendations and exit")
    args = parser.parse_args()

    if args.show:
        _print_recent(5)
        return

    if args.loop:
        interval_s = args.interval * 3600
        print(f"[optimizer] Continuous mode (interval={args.interval}h)")
        while True:
            run_once()
            next_run = datetime.now(timezone.utc).isoformat()
            print(f"[optimizer] Sleeping {args.interval}h until next run...")
            time.sleep(interval_s)
    else:
        run_once()


if __name__ == "__main__":
    main()
