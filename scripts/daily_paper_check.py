#!/usr/bin/env python3
"""Daily paper trading health check.

Prints a concise summary of paper trading status:
  - Accounting identity
  - Open and closed position counts
  - Recent cycle health
  - PnL summary
"""
import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from state.db import check_accounting

DB_DEFAULT = "data/paper_bot.db"

WATCHED_STRATEGIES = {"strategy_value_entry", "strategy_cross_city", "strategy_disagreement"}
SILENCE_THRESHOLD = 50


def main():
    parser = argparse.ArgumentParser(description="Daily paper trading health check")
    parser.add_argument("--db", default=DB_DEFAULT)
    args = parser.parse_args()

    if args.db != DB_DEFAULT and "paper" not in args.db:
        print(f"WARNING: this script is designed for paper DB, got {args.db}", file=sys.stderr)

    if not Path(args.db).exists():
        print(f"DB not found: {args.db}")
        sys.exit(1)

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row

    print(f"\n=== Daily Paper Check — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} ===\n")

    # Portfolio
    port = conn.execute("SELECT bankroll, total_pnl, cash_available FROM portfolio WHERE id=1").fetchone()
    if port:
        print(f"Portfolio:")
        print(f"  Bankroll:      ${port['bankroll']:.2f}")
        print(f"  Cash:          ${port['cash_available']:.2f}")
        print(f"  Total PnL:     ${port['total_pnl']:.2f}")

    # Accounting identity
    errors = check_accounting(conn)
    if errors:
        print(f"\n  ACCOUNTING ERRORS:")
        for e in errors:
            print(f"    {e}")
    else:
        print(f"  Accounting identity: PASS")

    # Positions
    open_pos = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE status NOT IN "
        "('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"
    ).fetchone()[0]
    won = conn.execute("SELECT COUNT(*) FROM positions WHERE status='WON'").fetchone()[0]
    lost = conn.execute("SELECT COUNT(*) FROM positions WHERE status='LOST'").fetchone()[0]
    exited = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE status IN ('EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"
    ).fetchone()[0]
    print(f"\nPositions:")
    print(f"  Open:          {open_pos}")
    print(f"  WON:           {won}")
    print(f"  LOST:          {lost}")
    print(f"  Exited:        {exited}")
    total_settled = won + lost
    if total_settled > 0:
        win_rate = won / total_settled
        print(f"  Win rate:      {win_rate:.1%} ({won}/{total_settled} settled)")

    # Realized PnL from closed positions
    realized_row = conn.execute(
        "SELECT COALESCE(SUM(realized_pnl), 0) FROM positions WHERE realized_pnl IS NOT NULL"
    ).fetchone()
    if realized_row:
        print(f"  Realized PnL:  ${realized_row[0]:.2f}")

    # Cycle health
    cycles = conn.execute("SELECT COUNT(*) FROM cycle_history").fetchone()[0]
    last_cycle = conn.execute(
        "SELECT MAX(timestamp) FROM cycle_history"
    ).fetchone()[0]
    print(f"\nCycles:")
    print(f"  Total:         {cycles}")
    print(f"  Last:          {last_cycle or 'none'}")

    # Stale loop detection
    if last_cycle:
        from datetime import timedelta
        try:
            last_dt = datetime.fromisoformat(last_cycle.replace("Z", "+00:00"))
            gap_minutes = (datetime.now(timezone.utc) - last_dt).total_seconds() / 60
            print(f"  Last cycle gap: {gap_minutes:.0f} min")
            if gap_minutes > 30:
                errors.append(f"Loop appears stalled: last cycle was {gap_minutes:.0f} minutes ago")
        except Exception:
            pass
    else:
        errors.append("No cycles recorded yet")

    # Optimization gate status
    n_settled = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE status IN ('WON','LOST') "
        "AND realized_pnl IS NOT NULL "
        "AND source_env = 'paper'"
    ).fetchone()[0]
    print(f"\nOptimization gate: {'LOCKED' if n_settled < 50 else 'UNLOCKED'} ({n_settled}/50 settled)")

    # Strategy silence check
    has_health_table = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='component_health'"
    ).fetchone()[0]
    if has_health_table:
        ok_count = 0
        for strat in sorted(WATCHED_STRATEGIES):
            rows = conn.execute(
                "SELECT detail FROM component_health WHERE component=? "
                "ORDER BY ts DESC LIMIT ?",
                (strat, SILENCE_THRESHOLD),
            ).fetchall()
            if len(rows) < SILENCE_THRESHOLD:
                ok_count += 1  # not enough data yet — warmup
                continue
            all_zero_signals = all(
                "signals=0" in (r[0] or "") for r in rows
            )
            has_rejections = any(
                "rejections=" in (r[0] or "") for r in rows
            )
            if all_zero_signals and not has_rejections:
                msg = f"Strategy {strat} is SILENT: 0 signals and 0 rejections for last {SILENCE_THRESHOLD} cycles"
                print(f"  ALERT: {msg}")
                errors.append(msg)
            else:
                ok_count += 1
        print(f"\nStrategy silence check: {ok_count}/{len(WATCHED_STRATEGIES)} watched strategies OK")

    print()
    if errors:
        print(f"FAIL: {len(errors)} health check failure(s)")
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
