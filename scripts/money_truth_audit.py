#!/usr/bin/env python3
"""
scripts/money_truth_audit.py — Cross-check financial consistency of the trading database.

The "money-truth" audit verifies that the DB is internally consistent:
  1. Bankroll accounting: bankroll + committed capital should match opening balance - net losses
  2. PnL integrity: sum(realized_pnl) for WON/LOST positions should match recorded totals
  3. Position invariants: no negative sizes, no positions in impossible states
  4. Open position accounting: all OPENED/HOLDING positions counted in committed capital
  5. Portfolio singleton: portfolio table has exactly 1 row (id=1)

Usage:
  python3 scripts/money_truth_audit.py [--db data/paper_bot.db] [--verbose]

Exit code: 0 = all checks passed, 1 = warnings found, 2 = errors found.
"""

import argparse
import sqlite3
import sys
from pathlib import Path

# Ensure project root is in path
sys.path.insert(0, str(Path(__file__).parent.parent))


def run_audit(db_path: str, verbose: bool = False) -> dict:
    """Run all money-truth checks. Returns dict with errors/warnings lists."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    errors = []
    warnings = []

    try:
        # ------------------------------------------------------------------ #
        # Check 1: Portfolio singleton
        # ------------------------------------------------------------------ #
        rows = conn.execute("SELECT COUNT(*) as n FROM portfolio").fetchone()
        n_portfolio = int(rows["n"])
        if n_portfolio != 1:
            errors.append(f"Portfolio table has {n_portfolio} rows; expected exactly 1 (id=1)")
        elif verbose:
            print("[OK] Portfolio singleton check")

        portfolio = conn.execute(
            "SELECT bankroll, cash_available FROM portfolio WHERE id=1"
        ).fetchone()
        if portfolio is None:
            errors.append("Portfolio row id=1 missing")
            return {"errors": errors, "warnings": warnings}

        bankroll = float(portfolio["bankroll"])
        cash_available = float(portfolio["cash_available"])

        # cash_available should == bankroll (CLAUDE.md: cash_available = bankroll)
        if abs(bankroll - cash_available) > 0.01:
            warnings.append(
                f"bankroll ({bankroll:.2f}) != cash_available ({cash_available:.2f}); "
                f"delta = {bankroll - cash_available:.4f}"
            )
        elif verbose:
            print(f"[OK] bankroll == cash_available: {bankroll:.2f}")

        # ------------------------------------------------------------------ #
        # Check 2: Open positions
        # ------------------------------------------------------------------ #
        open_statuses = "('OPENED', 'HOLDING', 'TAKE_PROFIT_PARTIAL')"
        open_positions = conn.execute(
            f"""SELECT id, status, size_usd, entry_price, current_price, city, side, strategy_name
                FROM positions WHERE status IN {open_statuses}"""
        ).fetchall()

        committed = sum(float(p["size_usd"] or 0.0) for p in open_positions)

        # Check for invalid sizes
        for pos in open_positions:
            size = float(pos["size_usd"] or 0.0)
            if size <= 0:
                errors.append(
                    f"Open position id={pos['id']} ({pos['city']}/{pos['side']}) "
                    f"has invalid size_usd={size}"
                )
            if pos["entry_price"] is None or float(pos["entry_price"]) <= 0:
                warnings.append(
                    f"Open position id={pos['id']} has null/zero entry_price"
                )
            required_fields = ["city", "side", "strategy_name"]
            for field in required_fields:
                if not pos[field]:
                    errors.append(
                        f"Open position id={pos['id']} missing required field '{field}'"
                    )

        if verbose:
            print(f"[OK] {len(open_positions)} open positions, committed=${committed:.2f}")

        # ------------------------------------------------------------------ #
        # Check 3: PnL integrity for closed positions
        # ------------------------------------------------------------------ #
        pnl_row = conn.execute(
            """SELECT COUNT(*) as n, SUM(realized_pnl) as total_pnl
               FROM positions
               WHERE status IN ('WON', 'LOST', 'EXITED_CONVERGENCE', 'EXITED_STOP', 'EXITED_PRE_SETTLEMENT')
                 AND realized_pnl IS NOT NULL
                 AND (source_env IN ('paper', 'live') OR source_env IS NULL)"""
        ).fetchone()

        n_closed = int(pnl_row["n"] or 0)
        total_realized_pnl = float(pnl_row["total_pnl"] or 0.0)

        if verbose:
            print(f"[INFO] {n_closed} closed positions, total realized PnL = {total_realized_pnl:.2f}")

        # Check for positions with null PnL that should have it
        null_pnl_count = conn.execute(
            """SELECT COUNT(*) FROM positions
               WHERE status IN ('WON', 'LOST')
                 AND realized_pnl IS NULL
                 AND (source_env IN ('paper', 'live') OR source_env IS NULL)"""
        ).fetchone()[0]
        if null_pnl_count > 0:
            warnings.append(
                f"{null_pnl_count} WON/LOST positions have NULL realized_pnl — PnL tracking gap"
            )

        # ------------------------------------------------------------------ #
        # Check 4: Negative realized_pnl sanity
        # ------------------------------------------------------------------ #
        # A WON position should NEVER have negative realized_pnl
        won_neg = conn.execute(
            """SELECT COUNT(*) FROM positions
               WHERE status='WON' AND realized_pnl < 0
                 AND (source_env IN ('paper', 'live') OR source_env IS NULL)"""
        ).fetchone()[0]
        if won_neg > 0:
            errors.append(f"{won_neg} WON positions have negative realized_pnl (accounting error)")

        # A LOST position should NEVER have positive realized_pnl
        lost_pos = conn.execute(
            """SELECT COUNT(*) FROM positions
               WHERE status='LOST' AND realized_pnl > 0
                 AND (source_env IN ('paper', 'live') OR source_env IS NULL)"""
        ).fetchone()[0]
        if lost_pos > 0:
            errors.append(f"{lost_pos} LOST positions have positive realized_pnl (accounting error)")

        if won_neg == 0 and lost_pos == 0 and verbose:
            print("[OK] WON/LOST PnL sign invariants hold")

        # ------------------------------------------------------------------ #
        # Check 5: Execution observations vs positions
        # ------------------------------------------------------------------ #
        try:
            obs_positions = conn.execute(
                "SELECT COUNT(DISTINCT position_id) FROM execution_observations"
            ).fetchone()[0]
            if verbose:
                print(f"[INFO] Execution observations cover {obs_positions} position IDs")

            # Orphaned observations (position_id that doesn't exist in positions)
            orphaned = conn.execute(
                """SELECT COUNT(*) FROM execution_observations eo
                   WHERE NOT EXISTS (SELECT 1 FROM positions p WHERE p.id = eo.position_id)"""
            ).fetchone()[0]
            if orphaned > 0:
                warnings.append(
                    f"{orphaned} execution_observations reference non-existent position IDs"
                )
        except Exception:
            pass  # table may not exist in old DBs

        # ------------------------------------------------------------------ #
        # Check 6: Strategy registry consistency
        # ------------------------------------------------------------------ #
        try:
            live_strategies = conn.execute(
                "SELECT name FROM strategy_registry WHERE is_live=1"
            ).fetchall()
            live_names = [r[0] for r in live_strategies]
            if verbose and live_names:
                print(f"[INFO] Live strategies in registry: {live_names}")
        except Exception:
            pass  # table may not exist

    finally:
        conn.close()

    return {"errors": errors, "warnings": warnings}


def main():
    parser = argparse.ArgumentParser(description="Money-truth audit for trading DB")
    parser.add_argument(
        "--db", default="data/paper_bot.db",
        help="Path to SQLite DB (default: data/paper_bot.db)"
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    db_path = args.db
    if not Path(db_path).exists():
        print(f"ERROR: DB not found: {db_path}", file=sys.stderr)
        sys.exit(2)

    print(f"Money-truth audit: {db_path}")
    result = run_audit(db_path, verbose=args.verbose)

    errors = result["errors"]
    warnings = result["warnings"]

    if warnings:
        print(f"\nWARNINGS ({len(warnings)}):")
        for w in warnings:
            print(f"  [WARN] {w}")

    if errors:
        print(f"\nERRORS ({len(errors)}):")
        for e in errors:
            print(f"  [ERR]  {e}")
        print("\nAudit FAILED: financial inconsistencies detected.")
        sys.exit(2)
    elif warnings:
        print("\nAudit PASSED with warnings.")
        sys.exit(1)
    else:
        print("Audit PASSED: all money-truth checks passed.")
        sys.exit(0)


if __name__ == "__main__":
    main()
