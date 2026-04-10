#!/usr/bin/env python3
"""
Rejection funnel analysis.

Aggregates rejection reasons from:
  1. cycle_history.rejection_breakdown_json (per-cycle summaries)
  2. signal_log.rejection_reason (individual signals, for city breakdown
     and high-margin rejection analysis)
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

DB_PATH = "data/paper_bot.db"

conn = sqlite3.connect(DB_PATH)
conn.row_factory = sqlite3.Row

# ── 1. Aggregate rejection breakdown from cycle_history ──────────────────────
print("=" * 60)
print("REJECTION FUNNEL — cycle_history.rejection_breakdown_json")
print("=" * 60)

cycle_rows = conn.execute(
    "SELECT rejection_breakdown_json FROM cycle_history WHERE rejection_breakdown_json IS NOT NULL ORDER BY id"
).fetchall()

reason_totals: dict[str, int] = defaultdict(int)
cycle_count = 0
total_signals_cycle = 0

for row in cycle_rows:
    try:
        breakdown = json.loads(row["rejection_breakdown_json"])
        for reason, count in breakdown.items():
            reason_totals[reason] += count
            total_signals_cycle += count
        cycle_count += 1
    except (json.JSONDecodeError, TypeError):
        pass

print(f"Cycles with rejection data: {cycle_count}")
print(f"Total rejection events: {total_signals_cycle}")
print()
print(f"{'Reason':<35} {'Count':>7}  {'%':>6}")
print("-" * 52)
for reason, count in sorted(reason_totals.items(), key=lambda x: -x[1])[:10]:
    pct = count / total_signals_cycle * 100 if total_signals_cycle else 0
    print(f"  {reason:<33} {count:>7}  {pct:>5.1f}%")

# ── 2. signal_log: city-level signal vs rejection breakdown ──────────────────
print()
print("=" * 60)
print("REJECTION FUNNEL — signal_log (individual signals)")
print("=" * 60)

# Check if decision_margin column exists
has_margin = any(
    col[1] == "decision_margin"
    for col in conn.execute("PRAGMA table_info(signal_log)").fetchall()
)
print(f"decision_margin column present: {has_margin}")

total_sig = conn.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
total_rejected = conn.execute(
    "SELECT COUNT(*) FROM signal_log WHERE rejection_reason IS NOT NULL"
).fetchone()[0]
total_executable = total_sig - total_rejected
print(f"\nTotal signals: {total_sig}")
print(f"  Executable (no rejection): {total_executable} ({total_executable/total_sig*100:.1f}%)")
print(f"  Rejected:                  {total_rejected} ({total_rejected/total_sig*100:.1f}%)")

# Top rejection reasons from signal_log
print()
print(f"{'Reason':<35} {'Count':>7}  {'%':>6}")
print("-" * 52)
sig_reasons = conn.execute(
    """SELECT rejection_reason, COUNT(*) as n
       FROM signal_log
       WHERE rejection_reason IS NOT NULL
       GROUP BY rejection_reason
       ORDER BY n DESC
       LIMIT 10"""
).fetchall()
for r in sig_reasons:
    pct = r["n"] / total_rejected * 100 if total_rejected else 0
    print(f"  {(r['rejection_reason'] or 'NULL'):<33} {r['n']:>7}  {pct:>5.1f}%")

# ── 3. City: signals generated vs rejections ─────────────────────────────────
print()
print("── City: Signals vs Rejections ──")
print(f"{'City':<8} {'Signals':>8} {'Rejected':>9} {'Rej%':>6}")
print("-" * 35)
city_stats = conn.execute(
    """SELECT city,
              COUNT(*) as total,
              SUM(CASE WHEN rejection_reason IS NOT NULL THEN 1 ELSE 0 END) as rejected
       FROM signal_log
       WHERE city IS NOT NULL
       GROUP BY city
       ORDER BY total DESC
       LIMIT 15"""
).fetchall()
for c in city_stats:
    pct = c["rejected"] / c["total"] * 100 if c["total"] else 0
    print(f"  {c['city']:<6} {c['total']:>8} {c['rejected']:>9} {pct:>5.1f}%")

# ── 4. High-margin rejected signals ──────────────────────────────────────────
if has_margin:
    print()
    print("── Rejected signals with decision_margin > 0.10 ──")
    high_margin = conn.execute(
        """SELECT city, ticker, rejection_reason, decision_margin, fair_value, market_price
           FROM signal_log
           WHERE rejection_reason IS NOT NULL
             AND decision_margin > 0.10
           ORDER BY decision_margin DESC
           LIMIT 20"""
    ).fetchall()
    if high_margin:
        print(f"Count: {len(high_margin)} (showing top 20)")
        print(f"{'City':<6} {'Ticker':<25} {'Reason':<30} {'Margin':>7}")
        print("-" * 72)
        for r in high_margin:
            print(f"  {r['city']:<4} {(r['ticker'] or ''):<23} {(r['rejection_reason'] or ''):<28} {r['decision_margin']:>7.3f}")
    else:
        print("  None found — no over-filtering detected at margin > 0.10")

    # Summary count
    hm_count = conn.execute(
        "SELECT COUNT(*) FROM signal_log WHERE rejection_reason IS NOT NULL AND decision_margin > 0.10"
    ).fetchone()[0]
    pct_hm = hm_count / total_rejected * 100 if total_rejected else 0
    print(f"\nHigh-margin rejections (>0.10): {hm_count} ({pct_hm:.1f}% of all rejections)")
else:
    print("\ndecision_margin column not available — skipping high-margin analysis")

conn.close()
