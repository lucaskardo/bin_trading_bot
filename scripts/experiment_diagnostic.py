#!/usr/bin/env python3
"""
Experiment platform diagnostic script.

Usage:
    python3 scripts/experiment_diagnostic.py [--repair] [--settle]

Checks:
  [OK]/[FAIL] for each health dimension.
  --repair: self-heal corrupt DB or recreate missing tables
  --settle: run settle_frontier_decisions against paper_bot.db (read-only)
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

# Ensure repo root is in sys.path
_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from experiments.storage import EXPERIMENT_DB_PATH, _open_experiment_connection
from experiments.health import _REQUIRED_TABLES, verify_experiment_db


def check_db_exists() -> tuple[bool, str]:
    if not EXPERIMENT_DB_PATH.exists():
        return False, f"DB not found at {EXPERIMENT_DB_PATH}"
    try:
        conn = sqlite3.connect(str(EXPERIMENT_DB_PATH))
        conn.execute("SELECT 1")
        conn.close()
        size_mb = EXPERIMENT_DB_PATH.stat().st_size / (1024 * 1024)
        return True, f"DB exists ({size_mb:.1f} MB)"
    except sqlite3.DatabaseError as exc:
        return False, f"DB corrupt: {exc}"


def check_tables() -> tuple[bool, str]:
    try:
        conn = _open_experiment_connection(EXPERIMENT_DB_PATH)
        ok, msg = verify_experiment_db(conn)
        conn.close()
        return ok, msg
    except Exception as exc:
        return False, str(exc)


def check_snapshots() -> tuple[bool, str]:
    try:
        conn = _open_experiment_connection(EXPERIMENT_DB_PATH)
        count = conn.execute("SELECT COUNT(*) FROM experiment_snapshots").fetchone()[0]
        latest = conn.execute("SELECT MAX(created_at) FROM experiment_snapshots").fetchone()[0]
        conn.close()
        if count == 0:
            return False, "No snapshots captured yet"
        return True, f"{count} snapshots, latest: {latest}"
    except Exception as exc:
        return False, str(exc)


def check_decisions() -> tuple[bool, str]:
    try:
        conn = _open_experiment_connection(EXPERIMENT_DB_PATH)
        total = conn.execute("SELECT COUNT(*) FROM experiment_decisions").fetchone()[0]
        settled = conn.execute(
            "SELECT COUNT(*) FROM experiment_decisions WHERE classification IS NOT NULL"
        ).fetchone()[0]
        conn.close()
        if total == 0:
            return False, "No decisions recorded yet"
        return True, f"{total} decisions, {settled} settled"
    except Exception as exc:
        return False, str(exc)


def check_freshness() -> tuple[bool, str]:
    try:
        conn = _open_experiment_connection(EXPERIMENT_DB_PATH)
        latest = conn.execute("SELECT MAX(created_at) FROM experiment_snapshots").fetchone()[0]
        conn.close()
        if latest is None:
            return False, "No snapshots to check freshness"
        latest_dt = datetime.fromisoformat(latest.replace("Z", "+00:00"))
        age = datetime.now(timezone.utc) - latest_dt
        if age > timedelta(hours=2):
            return False, f"Latest snapshot is {age} old (threshold: 2h)"
        return True, f"Latest snapshot {age.seconds // 60}m old"
    except Exception as exc:
        return False, str(exc)


def check_no_contamination() -> tuple[bool, str]:
    contamination = []
    for db_path in [Path("data/paper_bot.db"), Path("data/bot.db")]:
        if not db_path.exists():
            continue
        try:
            conn = sqlite3.connect(str(db_path))
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            conn.close()
            found = _REQUIRED_TABLES & tables
            if found:
                contamination.append(f"{db_path}: {found}")
        except Exception:
            pass
    if contamination:
        return False, f"CONTAMINATION: {contamination}"
    return True, "No experiment tables in official DBs"


def check_capture_health() -> tuple[bool, str]:
    try:
        conn = _open_experiment_connection(EXPERIMENT_DB_PATH)
        try:
            rows = conn.execute(
                "SELECT capture_ms, status FROM experiment_health_log ORDER BY id DESC LIMIT 100"
            ).fetchall()
        except sqlite3.OperationalError:
            conn.close()
            return True, "No health log yet"

        if not rows:
            conn.close()
            return True, "No health log entries yet"

        failed_recent = sum(1 for r in rows if r["status"] != "ok")
        ms_values = [float(r["capture_ms"] or 0.0) for r in rows]
        ms_values.sort()
        p95 = ms_values[int(len(ms_values) * 0.95)] if ms_values else 0.0
        conn.close()

        if failed_recent > 3:
            return False, f"{failed_recent}/100 recent captures failed, p95={p95:.0f}ms"
        return True, f"{failed_recent}/100 recent failures, p95={p95:.0f}ms"
    except Exception as exc:
        return False, str(exc)


def check_db_size() -> tuple[bool, str]:
    import experiments.storage as _exp_storage
    path = _exp_storage.EXPERIMENT_DB_PATH
    if not path.exists():
        return False, "DB not found"
    size_mb = path.stat().st_size / (1024 * 1024)
    if size_mb > 100:
        return False, f"DB is {size_mb:.1f} MB (threshold: 100 MB)"
    return True, f"DB size: {size_mb:.1f} MB"


def do_repair() -> None:
    print("[repair] Checking experiment DB...")
    if not EXPERIMENT_DB_PATH.exists():
        print("[repair] DB not found — creating fresh")
        from experiments.storage import init_experiment_db
        init_experiment_db(EXPERIMENT_DB_PATH)
        print("[repair] Fresh DB created")
        return

    try:
        conn = sqlite3.connect(str(EXPERIMENT_DB_PATH))
        conn.execute("SELECT 1")
        conn.close()
        # DB is readable — run init to create any missing tables
        from experiments.storage import init_experiment_db
        init_experiment_db(EXPERIMENT_DB_PATH)
        print("[repair] Tables verified/created")
    except sqlite3.DatabaseError:
        from experiments.health import self_heal_db
        conn = self_heal_db(EXPERIMENT_DB_PATH)
        if conn:
            print("[repair] Self-healed corrupt DB")
        else:
            print("[repair] ERROR: self-heal failed")


def do_settle() -> None:
    paper_db = Path("data/paper_bot.db")
    if not paper_db.exists():
        print("[settle] paper_bot.db not found — skipping")
        return
    try:
        from experiments.storage import init_experiment_db
        from experiments.frontier import settle_frontier_decisions
        from state.db import _open_connection
        exp_conn = init_experiment_db(EXPERIMENT_DB_PATH)
        off_conn = _open_connection(paper_db)
        settled = settle_frontier_decisions(exp_conn, off_conn)
        print(f"[settle] Settled {settled} decisions")
    except Exception as exc:
        print(f"[settle] Error: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Experiment platform diagnostic")
    parser.add_argument("--repair", action="store_true", help="Self-heal corrupt or missing DB")
    parser.add_argument("--settle", action="store_true", help="Settle frontier decisions")
    args = parser.parse_args()

    if args.repair:
        do_repair()
        return

    if args.settle:
        do_settle()
        return

    checks = [
        ("DB exists", check_db_exists),
        ("Tables", check_tables),
        ("Snapshots", check_snapshots),
        ("Decisions", check_decisions),
        ("Freshness", check_freshness),
        ("No contamination", check_no_contamination),
        ("Capture health", check_capture_health),
        ("DB size", check_db_size),
    ]

    passed = 0
    failed = 0
    for name, fn in checks:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, str(exc)
        status = "[OK]  " if ok else "[FAIL]"
        print(f"{status} {name}: {detail}")
        if ok:
            passed += 1
        else:
            failed += 1

    print(f"\n{passed}/{passed + failed} checks passed")
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()
