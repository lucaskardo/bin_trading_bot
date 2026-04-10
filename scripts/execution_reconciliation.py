#!/usr/bin/env python3
"""Execution reconciliation — compare intended vs actual trade economics.

Shows slippage, fees, and drag per position and in aggregate.

Usage:
    python3 scripts/execution_reconciliation.py --db data/paper_bot.db
    python3 scripts/execution_reconciliation.py --db data/paper_bot.db --last 50
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


def _get_conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def run_reconciliation(db_path: str, last: int | None = None) -> None:
    conn = _get_conn(db_path)
    try:
        limit_clause = f"LIMIT {last}" if last else ""
        rows = conn.execute(f"""
            SELECT
                eo.city,
                eo.side,
                eo.intended_price,
                eo.fill_price,
                eo.slippage_cents,
                eo.fees_paid,
                eo.size_usd,
                eo.depth_at_entry,
                p.realized_pnl,
                p.status
            FROM execution_observations eo
            LEFT JOIN positions p ON p.id = eo.position_id
            ORDER BY eo.id DESC
            {limit_clause}
        """).fetchall()
    except Exception as e:
        print(f"ERROR: {e}")
        return
    finally:
        conn.close()

    if not rows:
        print("No execution observations found.")
        return

    n = len(rows)
    print(f"\n{'='*70}")
    print(f"EXECUTION RECONCILIATION — {n} observation(s)")
    print(f"{'='*70}")

    # Per-position table
    print(f"\n{'City':<6} {'Side':<4} {'Intended':>10} {'Fill':>10} "
          f"{'Slip¢':>7} {'Fees':>7} {'Size':>8} {'PnL':>8}")
    print("-" * 65)
    for r in rows:
        intended = r["intended_price"] or 0.0
        fill = r["fill_price"] or 0.0
        slip = r["slippage_cents"] or 0.0
        fees = r["fees_paid"] or 0.0
        size = r["size_usd"] or 0.0
        pnl = r["realized_pnl"]
        pnl_str = f"${pnl:+.2f}" if pnl is not None else "  open"
        print(f"{(r['city'] or '?'):<6} {(r['side'] or '?'):<4} "
              f"{intended:>10.4f} {fill:>10.4f} "
              f"{slip:>7.2f} {fees:>7.3f} {size:>8.2f} {pnl_str:>8}")

    # Summary
    slippages = [r["slippage_cents"] or 0.0 for r in rows]
    fees_all = [r["fees_paid"] or 0.0 for r in rows]
    sizes = [r["size_usd"] or 0.0 for r in rows]
    pnls_settled = [r["realized_pnl"] for r in rows
                    if r["realized_pnl"] is not None]

    avg_slip = sum(slippages) / n
    total_fees = sum(fees_all)
    total_size = sum(sizes)
    fee_pct = (total_fees / total_size * 100) if total_size > 0 else 0.0
    total_drag = sum(slippages) / 100.0 + total_fees  # slip in $ + fees

    print(f"\nSUMMARY")
    print(f"  Avg slippage:      {avg_slip:.2f}¢")
    print(f"  Total fees:        ${total_fees:.3f} ({fee_pct:.2f}% of size)")
    print(f"  Total drag (est):  ${total_drag:.3f}")
    if pnls_settled:
        naive_pnl = sum(pnls_settled)
        print(f"  Realized PnL:      ${naive_pnl:+.3f} ({len(pnls_settled)} settled)")

    # By city
    city_data: dict[str, dict] = {}
    for r in rows:
        city = r["city"] or "?"
        if city not in city_data:
            city_data[city] = {"slip": [], "fees": [], "size": []}
        city_data[city]["slip"].append(r["slippage_cents"] or 0.0)
        city_data[city]["fees"].append(r["fees_paid"] or 0.0)
        city_data[city]["size"].append(r["size_usd"] or 0.0)

    print(f"\nBY CITY")
    print(f"  {'City':<6} {'N':>4} {'Avg Slip¢':>10} {'Fee%':>7}")
    for city, d in sorted(city_data.items(), key=lambda x: -sum(x[1]["slip"])):
        n_c = len(d["slip"])
        avg_s = sum(d["slip"]) / n_c
        sz = sum(d["size"])
        fp = (sum(d["fees"]) / sz * 100) if sz > 0 else 0.0
        print(f"  {city:<6} {n_c:>4} {avg_s:>10.2f} {fp:>7.2f}%")

    # By side
    yes_rows = [r for r in rows if r["side"] == "YES"]
    no_rows = [r for r in rows if r["side"] == "NO"]
    print(f"\nBY SIDE")
    for label, subset in [("YES", yes_rows), ("NO", no_rows)]:
        if subset:
            avg_s = sum(r["slippage_cents"] or 0.0 for r in subset) / len(subset)
            print(f"  {label}: n={len(subset)} avg_slip={avg_s:.2f}¢")

    print(f"{'='*70}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Execution reconciliation report.")
    parser.add_argument("--db", default="data/paper_bot.db", help="Path to DB")
    parser.add_argument("--last", type=int, default=None,
                        help="Show only last N observations")
    args = parser.parse_args()
    run_reconciliation(args.db, args.last)
