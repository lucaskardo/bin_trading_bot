"""
execution/calibration.py — Execution quality feedback for edge calibration.

Reads fill observations from execution_observations to compute realized
slippage stats. Used to calibrate the slippage assumption in edge calculations:
if fills consistently show higher slippage than the static param, edge is
overstated.

Hierarchy (uses first tier with enough data):
  1. (city, side)  — most specific
  2. (city)        — city-level
  3. global        — all fills
  4. None          — caller uses param default
"""
from __future__ import annotations

import sqlite3
from typing import Optional


_MIN_OBS = 5  # minimum fills required before trusting a slippage estimate


def get_expected_slippage_cents(
    conn: sqlite3.Connection,
    city: str,
    side: str,
    min_obs: int = _MIN_OBS,
) -> Optional[float]:
    """
    Return expected slippage in cents from observed fills, hierarchically.

    Tiers: (city, side) → (city) → global → None.
    Returns None if no tier has enough observations.

    Args:
        conn:    DB connection with execution_observations table.
        city:    City code (e.g. "NYC").
        side:    "YES" or "NO".
        min_obs: Minimum fills required to trust an estimate.
    """
    try:
        queries = [
            ("WHERE city=? AND side=? AND slippage_cents IS NOT NULL "
             "AND (source_env IN ('paper','live') OR source_env IS NULL)",
             (city, side.upper())),
            ("WHERE city=? AND slippage_cents IS NOT NULL "
             "AND (source_env IN ('paper','live') OR source_env IS NULL)",
             (city,)),
            ("WHERE slippage_cents IS NOT NULL "
             "AND (source_env IN ('paper','live') OR source_env IS NULL)",
             ()),
        ]
        for where, params in queries:
            row = conn.execute(
                f"SELECT AVG(slippage_cents), COUNT(*) FROM execution_observations {where}",
                params,
            ).fetchone()
            if row and row[1] is not None and row[1] >= min_obs and row[0] is not None:
                return float(row[0])
        return None
    except Exception:
        return None


def get_slippage_adjustment(
    conn: sqlite3.Connection,
    city: str,
    side: str,
    param_slippage_cents: float,
    min_obs: int = _MIN_OBS,
) -> float:
    """
    Return calibrated slippage in cents, using observed fills when available.

    Falls back to param_slippage_cents if insufficient data.

    Args:
        conn:                  DB connection.
        city:                  City code.
        side:                  "YES" or "NO".
        param_slippage_cents:  Static parameter default (from Params).
        min_obs:               Minimum observations for empirical estimate.

    Returns:
        Slippage in cents to use for edge calculation.
    """
    observed = get_expected_slippage_cents(conn, city, side, min_obs=min_obs)
    if observed is not None:
        # Use the max of observed and param — never be more optimistic than observed.
        return max(param_slippage_cents, observed)
    return param_slippage_cents


def compute_fill_quality_stats(
    conn: sqlite3.Connection,
    city: Optional[str] = None,
    source_env: Optional[str] = None,
) -> dict:
    """
    Compute aggregate fill quality stats for monitoring/reporting.

    Returns:
        dict with keys: n_fills, avg_slippage_cents, p90_slippage_cents,
                        avg_spread, avg_depth, cities (list).
    """
    try:
        where_parts = ["slippage_cents IS NOT NULL"]
        params: list = []
        if city:
            where_parts.append("city=?")
            params.append(city)
        if source_env:
            where_parts.append("source_env=?")
            params.append(source_env)
        where = "WHERE " + " AND ".join(where_parts) if where_parts else ""

        row = conn.execute(
            f"SELECT COUNT(*), AVG(slippage_cents), AVG(spread_at_entry), AVG(depth_at_entry) "
            f"FROM execution_observations {where}",
            params,
        ).fetchone()

        if not row or row[0] == 0:
            return {"n_fills": 0}

        n = int(row[0])

        # P90 slippage via sorted query
        slippage_rows = conn.execute(
            f"SELECT slippage_cents FROM execution_observations {where} "
            "ORDER BY slippage_cents LIMIT -1 OFFSET 0",
            params,
        ).fetchall()
        values = sorted(r[0] for r in slippage_rows if r[0] is not None)
        p90_idx = min(int(len(values) * 0.90), len(values) - 1)
        p90 = values[p90_idx] if values else None

        city_rows = conn.execute(
            f"SELECT DISTINCT city FROM execution_observations {where}",
            params,
        ).fetchall()

        return {
            "n_fills": n,
            "avg_slippage_cents": round(float(row[1]), 3) if row[1] is not None else None,
            "p90_slippage_cents": round(p90, 3) if p90 is not None else None,
            "avg_spread": round(float(row[2]), 4) if row[2] is not None else None,
            "avg_depth": round(float(row[3]), 2) if row[3] is not None else None,
            "cities": [r[0] for r in city_rows],
        }
    except Exception:
        return {"n_fills": 0, "error": "query_failed"}


# Price buckets matching PaperExecutor._PRICE_STRATA
_PRICE_BUCKETS = [(0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.0)]


def calibrate_paper_executor(conn: sqlite3.Connection) -> dict:
    """
    Compare paper-simulated slippage vs actual observed slippage per price bucket.

    Returns per-bucket calibration gaps to detect systematic bias in the paper
    executor's slippage model. A positive gap means paper was optimistic (modeled
    less slippage than observed); negative means pessimistic.

    Returns:
        dict with keys: buckets (list of per-bucket stats), overall_gap_cents,
                        n_paper_fills, n_live_fills, calibrated (bool).
    """
    try:
        # Actual slippage from live fills (ground truth)
        live_rows = conn.execute(
            """SELECT intended_price, AVG(slippage_cents) as avg_slip, COUNT(*) as n
               FROM execution_observations
               WHERE source_env='live' AND slippage_cents IS NOT NULL
               GROUP BY CAST(intended_price * 5 AS INT)  -- 0.2-wide buckets"""
        ).fetchall()

        # Paper simulated fills (what the paper executor predicted)
        paper_rows = conn.execute(
            """SELECT intended_price, AVG(slippage_cents) as avg_slip, COUNT(*) as n
               FROM execution_observations
               WHERE source_env='paper' AND slippage_cents IS NOT NULL
               GROUP BY CAST(intended_price * 5 AS INT)"""
        ).fetchall()

        # Overall averages
        live_all = conn.execute(
            "SELECT AVG(slippage_cents), COUNT(*) FROM execution_observations "
            "WHERE source_env='live' AND slippage_cents IS NOT NULL"
        ).fetchone()
        paper_all = conn.execute(
            "SELECT AVG(slippage_cents), COUNT(*) FROM execution_observations "
            "WHERE source_env='paper' AND slippage_cents IS NOT NULL"
        ).fetchone()

        n_live = int(live_all[1] or 0) if live_all else 0
        n_paper = int(paper_all[1] or 0) if paper_all else 0

        if n_live == 0:
            return {
                "n_paper_fills": n_paper,
                "n_live_fills": 0,
                "calibrated": None,
                "overall_gap_cents": None,
                "buckets": [],
                "note": "no live fills yet — calibration pending",
            }

        avg_live = float(live_all[0] or 0.0)
        avg_paper = float(paper_all[0] or 0.0) if n_paper > 0 else None
        overall_gap = (avg_paper - avg_live) if avg_paper is not None else None

        # Per-bucket breakdown
        buckets = []
        for lo, hi in _PRICE_BUCKETS:
            live_bucket = [r for r in live_rows
                           if r["intended_price"] is not None and lo <= r["intended_price"] < hi]
            paper_bucket = [r for r in paper_rows
                            if r["intended_price"] is not None and lo <= r["intended_price"] < hi]
            live_avg = float(live_bucket[0]["avg_slip"]) if live_bucket else None
            paper_avg = float(paper_bucket[0]["avg_slip"]) if paper_bucket else None
            gap = (paper_avg - live_avg) if (paper_avg is not None and live_avg is not None) else None
            buckets.append({
                "price_range": f"{lo:.1f}-{hi:.1f}",
                "live_avg_slip_cents": round(live_avg, 3) if live_avg is not None else None,
                "paper_avg_slip_cents": round(paper_avg, 3) if paper_avg is not None else None,
                "gap_cents": round(gap, 3) if gap is not None else None,
            })

        # Calibrated = overall gap within 0.5 cents
        calibrated = abs(overall_gap) < 0.5 if overall_gap is not None else None

        return {
            "n_paper_fills": n_paper,
            "n_live_fills": n_live,
            "avg_live_slip_cents": round(avg_live, 3),
            "avg_paper_slip_cents": round(avg_paper, 3) if avg_paper is not None else None,
            "overall_gap_cents": round(overall_gap, 3) if overall_gap is not None else None,
            "calibrated": calibrated,
            "buckets": buckets,
        }
    except Exception:
        return {"n_paper_fills": 0, "n_live_fills": 0, "calibrated": None, "error": "query_failed"}
