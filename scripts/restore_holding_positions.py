#!/usr/bin/env python3
"""
One-shot script: re-INSERT the 58 HOLDING positions exported before the Phase 2 wipe.

Source: data/holding_positions_pre_wipe.json
Target: data/paper_bot.db → positions table

Preserves all column values exactly as exported, including original id values.
Safe to re-run: uses INSERT OR IGNORE so duplicate ids are skipped.
"""

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
JSON_PATH = ROOT / "data" / "holding_positions_pre_wipe.json"
DB_PATH = ROOT / "data" / "paper_bot.db"

COLUMNS = [
    "id", "prediction_id", "strategy_name", "market_id", "ticker", "city",
    "target_date", "high_f", "low_f", "market_type", "exchange", "side",
    "size_usd", "entry_price", "current_price", "exit_price", "status",
    "entry_reason", "exit_reason", "hold_time_hours", "max_favorable_excursion",
    "max_adverse_excursion", "realized_pnl", "opened_at", "closed_at",
    "updated_at", "fair_value_at_entry", "edge_at_entry", "lead_hours_at_entry",
    "consensus_f_at_entry", "model_spread_f", "distance_to_threshold_f",
    "n_models_agreeing", "entry_fees", "cycle_id", "source_env",
]


def main():
    if not JSON_PATH.exists():
        print(f"ERROR: {JSON_PATH} not found", file=sys.stderr)
        sys.exit(1)
    if not DB_PATH.exists():
        print(f"ERROR: {DB_PATH} not found", file=sys.stderr)
        sys.exit(1)

    rows = json.loads(JSON_PATH.read_text())
    expected_holding = sum(1 for r in rows if r.get("status") == "HOLDING")
    print(f"Loaded {len(rows)} rows from JSON ({expected_holding} with status=HOLDING)")

    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA foreign_keys = OFF")

    placeholders = ", ".join("?" for _ in COLUMNS)
    col_list = ", ".join(COLUMNS)
    sql = f"INSERT OR IGNORE INTO positions ({col_list}) VALUES ({placeholders})"

    inserted = 0
    skipped = 0
    for row in rows:
        values = [row.get(c) for c in COLUMNS]
        cursor = conn.execute(sql, values)
        if cursor.rowcount == 1:
            inserted += 1
        else:
            skipped += 1

    conn.commit()

    # Verify
    count = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE status='HOLDING'"
    ).fetchone()[0]
    conn.close()

    print(f"Inserted: {inserted}  Skipped (already existed): {skipped}")
    print(f"positions WHERE status='HOLDING' → {count}")

    if count != 58:
        print(f"WARNING: expected 58 HOLDING rows, got {count}", file=sys.stderr)
        sys.exit(1)

    print("Restore complete.")


if __name__ == "__main__":
    main()
