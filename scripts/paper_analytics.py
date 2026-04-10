#!/usr/bin/env python3
"""
paper_analytics.py — Post-run analytics for paper trading data.
Read-only CLI; stdlib only (no pandas).

Usage:
    python3 scripts/paper_analytics.py [--db data/paper_bot.db]

Sections:
  1. Summary: trades, win rate, PnL, bankroll, avg hold hours, avg edge
  2. Exit Reason Analysis: count, avg_pnl, avg_hold_hours per reason
  3. City Performance: win rate, avg_pnl, avg_forecast_error (flags >4°F error)
  4. Entry Timing: performance bucketed by lead_hours
  5. Edge Evolution: how edge changes entry→hold→exit from snapshots
  6. Parameter Recommendations: data-driven suggestions
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path


TERMINAL = ("WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT")
WIN_STATUSES = ("WON",)
LOSS_STATUSES = ("LOST",)


def _conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _safe_mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _safe_pct(num: int, denom: int) -> float | None:
    return (num / denom * 100) if denom else None


def _hdr(title: str) -> None:
    print(f"\n{'=' * 60}")
    print(f"  {title}")
    print(f"{'=' * 60}")


# ─────────────────────────────────────────────────────────────────────────────
# Section 1: Summary
# ─────────────────────────────────────────────────────────────────────────────

def section_summary(conn: sqlite3.Connection) -> None:
    _hdr("1. Summary")

    # Portfolio
    row = conn.execute("SELECT bankroll, total_pnl FROM portfolio WHERE id=1").fetchone()
    bankroll = float(row["bankroll"]) if row else 0.0
    total_pnl = float(row["total_pnl"] or 0) if row else 0.0
    print(f"  Bankroll:   ${bankroll:,.2f}")
    print(f"  Total PnL:  ${total_pnl:,.2f}")

    # Closed positions
    closed = conn.execute(
        "SELECT realized_pnl, hold_time_hours, edge_at_entry, status "
        "FROM positions WHERE status IN (" + ",".join("?" * len(TERMINAL)) + ")",
        TERMINAL,
    ).fetchall()
    n_total = len(closed)
    n_won = sum(1 for r in closed if r["status"] == "WON")
    n_lost = sum(1 for r in closed if r["status"] == "LOST")
    n_exited = n_total - n_won - n_lost

    pnl_list = [float(r["realized_pnl"]) for r in closed if r["realized_pnl"] is not None]
    hold_list = [float(r["hold_time_hours"]) for r in closed if r["hold_time_hours"] is not None]
    edge_list = [float(r["edge_at_entry"]) for r in closed if r["edge_at_entry"] is not None]

    win_rate = _safe_pct(n_won, n_total)
    avg_hold = _safe_mean(hold_list)
    avg_edge = _safe_mean(edge_list)
    avg_pnl = _safe_mean(pnl_list)

    print(f"\n  Closed positions: {n_total}")
    print(f"  WON:              {n_won} | LOST: {n_lost} | Early exits: {n_exited}")
    print(f"  Win rate:         {win_rate:.1f}%" if win_rate is not None else "  Win rate:         N/A")
    print(f"  Avg PnL/trade:    ${avg_pnl:.2f}" if avg_pnl is not None else "  Avg PnL/trade:    N/A")
    print(f"  Avg hold hours:   {avg_hold:.1f}h" if avg_hold is not None else "  Avg hold hours:   N/A")
    print(f"  Avg edge at entry: {avg_edge:.3f}" if avg_edge is not None else "  Avg edge at entry: N/A")

    # Open positions
    open_rows = conn.execute(
        "SELECT COUNT(*) AS n FROM positions WHERE status NOT IN (" +
        ",".join("?" * len(TERMINAL)) + ")", TERMINAL
    ).fetchone()
    print(f"\n  Open positions:   {open_rows['n']}")


# ─────────────────────────────────────────────────────────────────────────────
# Section 2: Exit Reason Analysis
# ─────────────────────────────────────────────────────────────────────────────

def section_exit_reasons(conn: sqlite3.Connection) -> None:
    _hdr("2. Exit Reason Analysis")

    rows = conn.execute(
        "SELECT exit_reason, realized_pnl, hold_time_hours "
        "FROM positions WHERE exit_reason IS NOT NULL"
    ).fetchall()

    if not rows:
        print("  No exits recorded yet.")
        return

    by_reason: dict[str, dict] = defaultdict(lambda: {"pnls": [], "holds": [], "n": 0})
    for r in rows:
        reason = r["exit_reason"] or "unknown"
        by_reason[reason]["n"] += 1
        if r["realized_pnl"] is not None:
            by_reason[reason]["pnls"].append(float(r["realized_pnl"]))
        if r["hold_time_hours"] is not None:
            by_reason[reason]["holds"].append(float(r["hold_time_hours"]))

    total_n = sum(v["n"] for v in by_reason.values())
    print(f"  {'Reason':<30} {'Count':>6} {'Pct':>6} {'Avg PnL':>9} {'Avg Hold':>9}")
    print(f"  {'-'*30} {'-'*6} {'-'*6} {'-'*9} {'-'*9}")
    for reason, data in sorted(by_reason.items(), key=lambda x: -x[1]["n"]):
        pct = data["n"] / total_n * 100
        avg_pnl = _safe_mean(data["pnls"])
        avg_hold = _safe_mean(data["holds"])
        pnl_str = f"${avg_pnl:>7.2f}" if avg_pnl is not None else "       N/A"
        hold_str = f"{avg_hold:>7.1f}h" if avg_hold is not None else "       N/A"
        flag = " ⚠️  HIGH" if reason == "stale_forecast" and pct > 80 else ""
        print(f"  {reason:<30} {data['n']:>6} {pct:>5.1f}% {pnl_str} {hold_str}{flag}")


# ─────────────────────────────────────────────────────────────────────────────
# Section 3: City Performance
# ─────────────────────────────────────────────────────────────────────────────

def section_city_performance(conn: sqlite3.Connection) -> None:
    _hdr("3. City Performance")

    rows = conn.execute(
        "SELECT city, status, realized_pnl "
        "FROM positions WHERE status IN (" + ",".join("?" * len(TERMINAL)) + ")",
        TERMINAL,
    ).fetchall()

    if not rows:
        print("  No settled positions yet.")
        return

    # Also pull forecast error from trade_outcomes if available
    outcome_rows = conn.execute(
        "SELECT city, forecast_error FROM trade_outcomes WHERE forecast_error IS NOT NULL"
    ).fetchall()
    city_forecast_errors: dict[str, list[float]] = defaultdict(list)
    for r in outcome_rows:
        if r["forecast_error"] is not None:
            city_forecast_errors[r["city"]].append(float(r["forecast_error"]))

    by_city: dict[str, dict] = defaultdict(lambda: {"won": 0, "n": 0, "pnls": []})
    for r in rows:
        city = r["city"] or "UNKNOWN"
        by_city[city]["n"] += 1
        if r["realized_pnl"] is not None:
            by_city[city]["pnls"].append(float(r["realized_pnl"]))
        if r["status"] == "WON":
            by_city[city]["won"] += 1

    print(f"  {'City':<8} {'N':>5} {'Win%':>6} {'Avg PnL':>9} {'Fc Error':>9}")
    print(f"  {'-'*8} {'-'*5} {'-'*6} {'-'*9} {'-'*9}")
    for city, data in sorted(by_city.items(), key=lambda x: -x[1]["n"]):
        win_pct = _safe_pct(data["won"], data["n"])
        avg_pnl = _safe_mean(data["pnls"])
        errors = city_forecast_errors.get(city, [])
        avg_err = _safe_mean(errors)
        win_str = f"{win_pct:.0f}%" if win_pct is not None else "  N/A"
        pnl_str = f"${avg_pnl:>7.2f}" if avg_pnl is not None else "       N/A"
        err_str = f"{avg_err:>7.1f}°F" if avg_err is not None else "       N/A"
        flag = " ⚠️  HIGH ERROR" if avg_err is not None and avg_err > 4.0 else ""
        print(f"  {city:<8} {data['n']:>5} {win_str:>6} {pnl_str} {err_str}{flag}")


# ─────────────────────────────────────────────────────────────────────────────
# Section 4: Entry Timing by lead_hours
# ─────────────────────────────────────────────────────────────────────────────

def section_entry_timing(conn: sqlite3.Connection) -> None:
    _hdr("4. Entry Timing (lead_hours buckets)")

    rows = conn.execute(
        "SELECT lead_hours_at_entry, realized_pnl, status "
        "FROM positions WHERE status IN (" + ",".join("?" * len(TERMINAL)) + ")",
        TERMINAL,
    ).fetchall()

    if not rows:
        print("  No settled positions yet.")
        return

    buckets = {
        "0–6h":   (0, 6),
        "6–12h":  (6, 12),
        "12–24h": (12, 24),
        "24–48h": (24, 48),
        "48h+":   (48, 1e9),
    }
    by_bucket: dict[str, dict] = {k: {"n": 0, "won": 0, "pnls": []} for k in buckets}

    for r in rows:
        lh = r["lead_hours_at_entry"]
        if lh is None:
            continue
        lh = float(lh)
        for label, (lo, hi) in buckets.items():
            if lo <= lh < hi:
                by_bucket[label]["n"] += 1
                if r["realized_pnl"] is not None:
                    by_bucket[label]["pnls"].append(float(r["realized_pnl"]))
                if r["status"] == "WON":
                    by_bucket[label]["won"] += 1
                break

    print(f"  {'Bucket':<10} {'N':>5} {'Win%':>6} {'Avg PnL':>9} {'Total PnL':>11}")
    print(f"  {'-'*10} {'-'*5} {'-'*6} {'-'*9} {'-'*11}")
    for label in buckets:
        data = by_bucket[label]
        if data["n"] == 0:
            continue
        win_pct = _safe_pct(data["won"], data["n"])
        avg_pnl = _safe_mean(data["pnls"])
        total_pnl = sum(data["pnls"]) if data["pnls"] else 0.0
        win_str = f"{win_pct:.0f}%" if win_pct is not None else "  N/A"
        pnl_str = f"${avg_pnl:>7.2f}" if avg_pnl is not None else "       N/A"
        print(f"  {label:<10} {data['n']:>5} {win_str:>6} {pnl_str} ${total_pnl:>9.2f}")


# ─────────────────────────────────────────────────────────────────────────────
# Section 5: Edge Evolution (entry → hold → exit)
# ─────────────────────────────────────────────────────────────────────────────

def section_edge_evolution(conn: sqlite3.Connection) -> None:
    _hdr("5. Edge Evolution (entry → hold → exit)")

    try:
        rows = conn.execute(
            "SELECT snapshot_type, edge FROM paper_trade_snapshots WHERE edge IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        print("  paper_trade_snapshots table not found — run after next cycle.")
        return

    if not rows:
        print("  No snapshot data yet.")
        return

    by_type: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        if r["edge"] is not None:
            by_type[r["snapshot_type"]].append(float(r["edge"]))

    print(f"  {'Type':<10} {'N':>6} {'Avg Edge':>10} {'Min':>8} {'Max':>8}")
    print(f"  {'-'*10} {'-'*6} {'-'*10} {'-'*8} {'-'*8}")
    for snap_type in ("entry", "hold", "exit"):
        edges = by_type.get(snap_type, [])
        if not edges:
            print(f"  {snap_type:<10} {'0':>6}")
            continue
        avg = sum(edges) / len(edges)
        print(f"  {snap_type:<10} {len(edges):>6} {avg:>10.3f} {min(edges):>8.3f} {max(edges):>8.3f}")


# ─────────────────────────────────────────────────────────────────────────────
# Section 6: Parameter Recommendations
# ─────────────────────────────────────────────────────────────────────────────

def section_param_recommendations(conn: sqlite3.Connection) -> None:
    _hdr("6. Parameter Recommendations")

    recs: list[str] = []

    # Check stale_forecast dominance
    exit_rows = conn.execute(
        "SELECT exit_reason, COUNT(*) AS n FROM positions "
        "WHERE exit_reason IS NOT NULL GROUP BY exit_reason"
    ).fetchall()
    total_exits = sum(r["n"] for r in exit_rows)
    if total_exits > 0:
        stale_n = sum(r["n"] for r in exit_rows if r["exit_reason"] == "stale_forecast")
        stale_pct = stale_n / total_exits * 100
        if stale_pct > 60:
            recs.append(
                f"stale_forecast_hours: {stale_pct:.0f}% of exits are stale_forecast. "
                f"Current default is 6h (paper override is 24h). "
                f"If > 24h, forecasts are genuinely unavailable — check Open-Meteo connectivity."
            )

    # Check win rate
    closed = conn.execute(
        "SELECT status FROM positions WHERE status IN (" +
        ",".join("?" * len(TERMINAL)) + ")", TERMINAL
    ).fetchall()
    if len(closed) >= 10:
        won = sum(1 for r in closed if r["status"] == "WON")
        win_pct = won / len(closed) * 100
        if win_pct < 40:
            recs.append(
                f"min_executable_edge: Win rate is {win_pct:.0f}% (< 40%). "
                f"Consider raising min_executable_edge from 0.025 to 0.04–0.06 "
                f"to filter low-conviction trades."
            )
        elif win_pct > 70:
            recs.append(
                f"min_executable_edge: Win rate is {win_pct:.0f}% (> 70%). "
                f"Could lower min_executable_edge to capture more volume."
            )

    # Check avg edge
    edge_rows = conn.execute(
        "SELECT edge_at_entry FROM positions WHERE edge_at_entry IS NOT NULL AND "
        "status IN (" + ",".join("?" * len(TERMINAL)) + ")", TERMINAL
    ).fetchall()
    if len(edge_rows) >= 5:
        avg_edge = sum(float(r["edge_at_entry"]) for r in edge_rows) / len(edge_rows)
        if avg_edge < 0.04:
            recs.append(
                f"bracket_distance_min_f: Avg entry edge is {avg_edge:.3f} (< 0.04). "
                f"Too many low-edge entries. Consider raising bracket_distance_min_f from 0.5 to 1.0."
            )

    # Check max_hold_hours vs actual hold
    hold_rows = conn.execute(
        "SELECT hold_time_hours FROM positions WHERE hold_time_hours IS NOT NULL"
    ).fetchall()
    if len(hold_rows) >= 5:
        avg_hold = sum(float(r["hold_time_hours"]) for r in hold_rows) / len(hold_rows)
        if avg_hold < 1.0:
            recs.append(
                f"max_hold_hours: Avg hold is {avg_hold:.1f}h — positions are being exited very quickly. "
                f"Check stale_forecast and convergence thresholds."
            )

    if recs:
        for i, rec in enumerate(recs, 1):
            print(f"\n  [{i}] {rec}")
    else:
        print("  No strong recommendations yet — need more data (50+ settled trades).")
        if len(closed) < 50:
            print(f"  Currently {len(closed)} settled trades; target is 50+.")


# ─────────────────────────────────────────────────────────────────────────────
# Section 7: Settlement Pipeline Status
# ─────────────────────────────────────────────────────────────────────────────

def section_settlement_pipeline(conn: sqlite3.Connection) -> None:
    _hdr("7. Settlement Pipeline Status")

    from datetime import datetime, timezone, date as _date

    today = _date.today().isoformat()

    # Count positions by target_date that have passed but are still OPENED (should have settled)
    try:
        stuck_rows = conn.execute(
            "SELECT target_date, COUNT(*) AS n FROM positions "
            "WHERE status NOT IN (" + ",".join("?" * len(TERMINAL)) + ") "
            "AND target_date < ?",
            (*TERMINAL, today),
        ).fetchall()
        if stuck_rows:
            total_stuck = sum(r["n"] for r in stuck_rows)
            print(f"  Positions past target_date still OPENED: {total_stuck}")
            for r in stuck_rows:
                print(f"    {r['target_date']}: {r['n']} position(s) stuck")
        else:
            print("  No positions stuck past target_date (good).")
    except Exception as exc:
        print(f"  Could not check stuck positions: {exc}")

    # Count entries in settlement_cache table
    try:
        cache_count = conn.execute(
            "SELECT COUNT(*) AS n FROM settlement_cache"
        ).fetchone()
        n_cache = cache_count["n"] if cache_count else 0
        print(f"\n  Settlement cache entries: {n_cache}")
    except Exception:
        print("\n  settlement_cache table not found — settlement not yet run.")
        n_cache = 0

    # Show last 10 settlements with actual_high_f values
    if n_cache > 0:
        try:
            recent = conn.execute(
                "SELECT city, target_date, actual_high_f, fetched_at "
                "FROM settlement_cache ORDER BY fetched_at DESC LIMIT 10"
            ).fetchall()
            if recent:
                print(f"\n  Last {len(recent)} settlements:")
                print(f"  {'City':<8} {'Date':<12} {'Actual High':>12} {'Fetched At'}")
                print(f"  {'-'*8} {'-'*12} {'-'*12} {'-'*25}")
                for r in recent:
                    high_str = f"{float(r['actual_high_f']):.1f}°F" if r["actual_high_f"] is not None else "   N/A"
                    print(f"  {r['city'] or '?':<8} {r['target_date'] or '?':<12} {high_str:>12} {r['fetched_at'] or 'unknown'}")
        except Exception as exc:
            print(f"  Could not read settlement_cache: {exc}")

    # Flag if 0 WON/LOST after 48+ hours of running
    try:
        first_opened = conn.execute(
            "SELECT MIN(opened_at) AS first_open FROM positions"
        ).fetchone()
        if first_opened and first_opened["first_open"]:
            first_ts_str = first_opened["first_open"]
            try:
                first_ts = datetime.fromisoformat(first_ts_str)
                if first_ts.tzinfo is None:
                    first_ts = first_ts.replace(tzinfo=timezone.utc)
                hours_running = (datetime.now(timezone.utc) - first_ts).total_seconds() / 3600
                won_lost = conn.execute(
                    "SELECT COUNT(*) AS n FROM positions WHERE status IN ('WON','LOST')"
                ).fetchone()
                n_won_lost = won_lost["n"] if won_lost else 0
                if hours_running >= 48 and n_won_lost == 0:
                    print(
                        f"\n  WARNING: Bot has been running {hours_running:.0f}h "
                        f"but has 0 WON/LOST settlements. "
                        f"Check settlement pipeline and NOAA_CDO_TOKEN."
                    )
                else:
                    print(f"\n  Running ~{hours_running:.0f}h | WON/LOST count: {n_won_lost}")
            except Exception:
                pass
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Paper trading analytics")
    parser.add_argument("--db", default="data/paper_bot.db", help="Path to SQLite DB")
    args = parser.parse_args()

    if not Path(args.db).exists():
        print(f"DB not found: {args.db}")
        print("Tip: start a paper loop first with: python3 main.py --paper --loop")
        sys.exit(1)

    conn = _conn(args.db)
    print(f"\nAnalytics for: {args.db}")

    section_summary(conn)
    section_exit_reasons(conn)
    section_city_performance(conn)
    section_entry_timing(conn)
    section_edge_evolution(conn)
    section_param_recommendations(conn)
    section_settlement_pipeline(conn)
    print()


if __name__ == "__main__":
    main()
