#!/usr/bin/env python3
"""Reset the paper trading database.

Backs up current paper_bot.db, deletes it, runs one paper cycle to
recreate with fresh schema, and verifies the portfolio singleton.
"""
import subprocess
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

PAPER_DB = Path("data/paper_bot.db")
BACKUP_DIR = Path("data")


def main():
    # 1. Backup existing DB
    if PAPER_DB.exists():
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = BACKUP_DIR / f"paper_bot_backup_{ts}.db"
        import shutil
        shutil.copy2(PAPER_DB, backup)
        print(f"Backed up: {backup}")
        PAPER_DB.unlink()
        print(f"Deleted: {PAPER_DB}")
    else:
        print("No existing paper_bot.db found — starting fresh.")

    # 2. Run one paper cycle to recreate DB with fresh schema
    print("Running one paper cycle to recreate DB...")
    result = subprocess.run(
        [sys.executable, "main.py", "--paper"],
        capture_output=False,
        timeout=120,
    )
    if result.returncode != 0:
        print(f"ERROR: paper cycle exited with code {result.returncode}")
        sys.exit(1)

    # 3. Verify portfolio singleton
    if not PAPER_DB.exists():
        print("ERROR: paper_bot.db was not created!")
        sys.exit(1)

    conn = sqlite3.connect(str(PAPER_DB))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT bankroll, cash_available FROM portfolio WHERE id=1").fetchone()
    conn.close()

    if row is None:
        print("ERROR: portfolio singleton not found!")
        sys.exit(1)

    print(f"OK: portfolio bankroll=${row['bankroll']:.2f}, cash=${row['cash_available']:.2f}")
    print("Paper DB reset complete.")


if __name__ == "__main__":
    main()
