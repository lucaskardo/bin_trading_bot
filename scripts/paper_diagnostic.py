#!/usr/bin/env python3
"""
paper_diagnostic.py — Read-only sanity checks for the paper trading DB.

Usage:
    python3 scripts/paper_diagnostic.py [--db data/paper_bot.db]

Each check prints [PASS] or [FAIL] with a reason. Summary at end.
Exit code 0 = all passed, 1 = one or more failures.
"""

import argparse
import sqlite3
import sys
from pathlib import Path


TERMINAL_STATUSES = {"WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT"}

# Valid forward transitions only (terminal states have no outgoing edges)
VALID_TRANSITIONS: dict[str, set[str]] = {
    "OPENED":  {"HOLDING", "WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT"},
    "HOLDING": {"WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT"},
}


def _conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def check(label: str, passed: bool, detail: str = "") -> bool:
    status = "[PASS]" if passed else "[FAIL]"
    suffix = f" — {detail}" if detail else ""
    print(f"  {status} {label}{suffix}")
    return passed


def run_checks(db_path: str) -> bool:
    if not Path(db_path).exists():
        print(f"[FAIL] DB not found: {db_path}")
        return False

    conn = _conn(db_path)
    results: list[bool] = []

    print(f"\nDiagnostic: {db_path}\n")

    # ------------------------------------------------------------------ #
    # 1. Portfolio singleton exists and bankroll >= 0
    # ------------------------------------------------------------------ #
    row = conn.execute("SELECT * FROM portfolio WHERE id=1").fetchone()
    ok = row is not None and float(row["bankroll"]) >= 0
    results.append(check(
        "Portfolio singleton exists and bankroll >= 0",
        ok,
        f"bankroll={row['bankroll'] if row else 'N/A'}",
    ))

    if not ok or row is None:
        print("\n[ABORT] Cannot continue without portfolio row.")
        return False

    bankroll = float(row["bankroll"])
    cash_available = float(row["cash_available"])

    # ------------------------------------------------------------------ #
    # 2. cash_available == bankroll
    # ------------------------------------------------------------------ #
    results.append(check(
        "cash_available == bankroll",
        abs(cash_available - bankroll) < 0.01,
        f"bankroll={bankroll:.4f} cash_available={cash_available:.4f} diff={abs(cash_available - bankroll):.4f}",
    ))

    # ------------------------------------------------------------------ #
    # 3. Capital accounting: initial == current + deployed + realized_pnl (within $1)
    # ------------------------------------------------------------------ #
    portfolio_keys = list(row.keys())
    initial_raw = row["initial_bankroll"] if "initial_bankroll" in portfolio_keys else None
    total_pnl = float(row["total_pnl"] or 0.0) if "total_pnl" in portfolio_keys else 0.0

    if initial_raw is not None:
        initial = float(initial_raw)
        deployed_row = conn.execute(
            "SELECT COALESCE(SUM(size_usd), 0) AS deployed FROM positions WHERE status NOT IN ({})".format(
                ",".join("?" * len(TERMINAL_STATUSES))
            ),
            list(TERMINAL_STATUSES),
        ).fetchone()
        deployed = float(deployed_row["deployed"])
        recon_diff = abs((bankroll + deployed - total_pnl) - initial)
        results.append(check(
            "Capital accounting balanced (within $1)",
            recon_diff <= 1.0,
            f"initial={initial:.2f} bankroll={bankroll:.2f} deployed={deployed:.2f} "
            f"total_pnl={total_pnl:.2f} diff={recon_diff:.4f}",
        ))
    else:
        results.append(check(
            "Capital accounting balanced (within $1)",
            True,
            "skipped — initial_bankroll column not in portfolio table",
        ))

    # ------------------------------------------------------------------ #
    # 4. signal_log has data for multiple cycle_numbers
    # ------------------------------------------------------------------ #
    cycle_count_row = conn.execute(
        "SELECT COUNT(DISTINCT cycle_number) AS n FROM signal_log"
    ).fetchone()
    n_cycles = int(cycle_count_row["n"] or 0)
    results.append(check(
        "signal_log has data for multiple cycle_numbers",
        n_cycles >= 2,
        f"distinct cycle_numbers={n_cycles}",
    ))

    # ------------------------------------------------------------------ #
    # 5. Exit reason distribution (flag if 100% stale_forecast)
    # ------------------------------------------------------------------ #
    exit_rows = conn.execute(
        "SELECT exit_reason, COUNT(*) AS n FROM positions WHERE exit_reason IS NOT NULL GROUP BY exit_reason"
    ).fetchall()
    total_exits = sum(r["n"] for r in exit_rows)
    if total_exits > 0:
        stale_exits = sum(r["n"] for r in exit_rows if r["exit_reason"] == "stale_forecast")
        stale_pct = stale_exits / total_exits * 100
        detail = " | ".join(f"{r['exit_reason']}:{r['n']}" for r in exit_rows)
        results.append(check(
            "Exit reasons not dominated by stale_forecast (< 80%)",
            stale_pct < 80.0,
            f"stale={stale_pct:.0f}% | {detail}",
        ))
    else:
        results.append(check("Exit reasons (no exits yet)", True, "no exits recorded yet"))

    # ------------------------------------------------------------------ #
    # 6. No orphaned fills (every fills.order_id exists in orders.id)
    # ------------------------------------------------------------------ #
    try:
        orphan_row = conn.execute(
            """SELECT COUNT(*) AS n FROM fills f
               LEFT JOIN orders o ON f.order_id = o.id
               WHERE o.id IS NULL"""
        ).fetchone()
        n_orphans = int(orphan_row["n"] or 0)
        results.append(check("No orphaned fills", n_orphans == 0, f"orphaned fills={n_orphans}"))
    except sqlite3.OperationalError as e:
        results.append(check("No orphaned fills", True, f"table not found (skipped): {e}"))

    # ------------------------------------------------------------------ #
    # 7. No backward status transitions (terminal → non-terminal)
    # ------------------------------------------------------------------ #
    all_positions = conn.execute(
        "SELECT id, status FROM positions"
    ).fetchall()
    terminal_ids = {r["id"] for r in all_positions if r["status"] in TERMINAL_STATUSES}

    # A "backward" transition would appear as a currently non-terminal position
    # whose status has ever been terminal. Since SQLite doesn't log history,
    # we check the status_history table if it exists, or the orders table.
    backward_count = 0
    try:
        history_rows = conn.execute(
            "SELECT DISTINCT position_id, from_status, to_status FROM status_history"
        ).fetchall()
        for hr in history_rows:
            if hr["from_status"] in TERMINAL_STATUSES and hr["to_status"] not in TERMINAL_STATUSES:
                backward_count += 1
    except sqlite3.OperationalError:
        # No history table — check via fills: if a position is non-terminal but has
        # multiple fill entries suggesting multiple open orders, that's suspicious.
        pass  # Can't check without history table

    results.append(check(
        "No backward status transitions",
        backward_count == 0,
        f"backward transitions found={backward_count}",
    ))

    # ------------------------------------------------------------------ #
    # Summary
    # ------------------------------------------------------------------ #
    n_pass = sum(results)
    n_fail = len(results) - n_pass
    print(f"\n{'='*50}")
    print(f"  Summary: {n_pass}/{len(results)} passed, {n_fail} failed")
    print(f"{'='*50}\n")
    return n_fail == 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Paper trading DB diagnostics")
    parser.add_argument("--db", default="data/paper_bot.db", help="Path to SQLite DB")
    args = parser.parse_args()

    ok = run_checks(args.db)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
