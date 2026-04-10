"""
One-time cleanup: remove 55 EXITED_STOP positions that were created by a test
running against the production paper_bot.db. These have exit_reason='stale_forecast'
and closed_at starting with '2026-04-03T17:28'.

Recalculates bankroll from initial $10,000 minus sum of HOLDING position sizes.
Resets total_pnl to 0 (no real exits have occurred).
"""
import sqlite3
import sys
from pathlib import Path
from datetime import datetime, timezone

ROOT = Path(__file__).parent.parent
DB_PATH = ROOT / "data" / "paper_bot.db"
INITIAL_BANKROLL = 10_000.0


def main() -> None:
    if not DB_PATH.exists():
        print(f"ERROR: {DB_PATH} not found", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row

    # ── Identify contaminated rows ────────────────────────────────────────────
    contaminated = conn.execute(
        "SELECT id, ticker, size_usd, closed_at FROM positions "
        "WHERE exit_reason = 'stale_forecast' AND closed_at LIKE '2026-04-03T17:28%'"
    ).fetchall()

    if not contaminated:
        print("No contaminated rows found — nothing to do.")
        conn.close()
        return

    print(f"Found {len(contaminated)} contaminated EXITED_STOP positions.")
    for row in contaminated[:5]:
        print(f"  id={row['id']} ticker={row['ticker'][:20]}... closed_at={row['closed_at']}")
    if len(contaminated) > 5:
        print(f"  ... and {len(contaminated) - 5} more")

    # ── Sum open (HOLDING) position sizes ────────────────────────────────────
    open_row = conn.execute(
        "SELECT COALESCE(SUM(size_usd), 0.0) as total FROM positions "
        "WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP',"
        "                     'EXITED_PRE_SETTLEMENT')"
    ).fetchone()
    open_total = float(open_row["total"])
    new_bankroll = INITIAL_BANKROLL - open_total
    now = datetime.now(timezone.utc).isoformat()

    print(f"\nOpen position capital: ${open_total:.2f}")
    print(f"New bankroll:          ${new_bankroll:.2f} (${INITIAL_BANKROLL:.0f} - ${open_total:.2f})")
    print(f"New total_pnl:         $0.00")

    # ── Apply cleanup in a transaction ───────────────────────────────────────
    try:
        conn.execute("BEGIN")

        # Delete contaminated positions
        conn.execute(
            "DELETE FROM positions "
            "WHERE exit_reason = 'stale_forecast' AND closed_at LIKE '2026-04-03T17:28%'"
        )

        # Reset portfolio
        conn.execute(
            "UPDATE portfolio SET bankroll=?, cash_available=?, total_pnl=0.0, updated_at=? WHERE id=1",
            (new_bankroll, new_bankroll, now),
        )

        conn.execute("COMMIT")
    except Exception as exc:
        conn.execute("ROLLBACK")
        print(f"ERROR: transaction failed: {exc}", file=sys.stderr)
        conn.close()
        sys.exit(1)

    # ── Verify ────────────────────────────────────────────────────────────────
    remaining = conn.execute(
        "SELECT COUNT(*) as n FROM positions "
        "WHERE exit_reason = 'stale_forecast' AND closed_at LIKE '2026-04-03T17:28%'"
    ).fetchone()["n"]
    holding_count = conn.execute(
        "SELECT COUNT(*) as n FROM positions "
        "WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"
    ).fetchone()["n"]
    port = conn.execute("SELECT bankroll, total_pnl FROM portfolio WHERE id=1").fetchone()

    conn.close()

    print(f"\n--- Verification ---")
    print(f"Contaminated rows remaining: {remaining}  (expect 0)")
    print(f"HOLDING positions intact:    {holding_count}")
    print(f"Portfolio bankroll:          ${port['bankroll']:.2f}")
    print(f"Portfolio total_pnl:         ${port['total_pnl']:.2f}")
    print("\nCleanup complete.")


if __name__ == "__main__":
    main()
