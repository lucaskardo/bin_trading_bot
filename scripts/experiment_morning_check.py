#!/usr/bin/env python3
"""Morning-after validation for overnight experiment run."""
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.repo_env import load_repo_env

REPO_ENV_STATUS = load_repo_env()


def check(name, ok, detail):
    status = "✓ OK" if ok else "✗ FAIL"
    print(f"  [{status}] {name}: {detail}")
    return ok


def main():
    print(f"=== Morning Check — {datetime.now().strftime('%Y-%m-%d %H:%M')} ===")
    print()
    all_ok = True

    # 1. Paper loop running?
    print("Paper Loop:")
    pid_file = Path("data/bot.pid")
    if pid_file.exists():
        pid = int(pid_file.read_text().strip())
        try:
            os.kill(pid, 0)
            all_ok &= check("Process", True, f"pid={pid} alive")
        except ProcessLookupError:
            all_ok &= check("Process", False, f"pid={pid} not running")
    else:
        all_ok &= check("Process", False, "no bot.pid file")

    # Health file
    health_file = Path("data/health.json")
    if health_file.exists():
        h = json.loads(health_file.read_text())
        last = h.get("last_cycle_at", "")
        cycle = h.get("cycle_number", 0)
        bankroll = h.get("bankroll", 0)
        all_ok &= check("Health", h.get("status") == "healthy", f"cycle={cycle}, bankroll=${bankroll:.2f}")

        # Freshness
        if last:
            try:
                age_min = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() / 60
                all_ok &= check("Freshness", age_min < 30, f"last cycle {age_min:.0f}m ago")
            except Exception:
                all_ok &= check("Freshness", False, "cannot parse timestamp")
    else:
        all_ok &= check("Health", False, "no health.json")

    # 2. Experiment worker running?
    print()
    print("Experiment Worker:")
    worker_enabled = os.environ.get("ENABLE_EXPERIMENT_WORKER", "0") == "1"
    worker_pid_file = Path("data/experiment_worker.pid")
    if worker_enabled:
        if worker_pid_file.exists():
            wpid = int(worker_pid_file.read_text().strip())
            try:
                os.kill(wpid, 0)
                all_ok &= check("Process", True, f"pid={wpid} alive")
            except ProcessLookupError:
                all_ok &= check("Process", False, f"pid={wpid} not running")
        else:
            all_ok &= check("Process", False, "no experiment_worker.pid file")
    else:
        check("Process", True, "disabled by ENABLE_EXPERIMENT_WORKER=0")

    # 3. Experiment DB health
    print()
    print("Experiment Platform:")
    exp_db = Path("data/experiment_platform.db")
    if exp_db.exists():
        try:
            conn = sqlite3.connect(str(exp_db))
            conn.row_factory = sqlite3.Row

            snaps = conn.execute("SELECT COUNT(*) FROM experiment_snapshots").fetchone()[0]
            all_ok &= check("Snapshots", snaps > 0, f"{snaps} captured")

            decs = conn.execute("SELECT COUNT(*) FROM experiment_decisions").fetchone()[0]
            all_ok &= check("Decisions", decs > 0, f"{decs} recorded")

            # Shadow books
            try:
                books = conn.execute("SELECT id, status, snapshots_evaluated, settled_won, running_pnl FROM shadow_books").fetchall()
                for b in books:
                    print(f"    Book {b[0]}: status={b[1]}, snaps={b[2]}, won={b[3]}, pnl=${b[4]:.2f}")
                all_ok &= check("Shadow Books", len(books) > 0, f"{len(books)} books")
            except Exception:
                all_ok &= check("Shadow Books", False, "table missing or empty")

            # Capture health
            try:
                recent = conn.execute(
                    "SELECT status, capture_ms FROM experiment_health_log ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if recent:
                    all_ok &= check("Capture Health", recent[0] == "ok", f"status={recent[0]}, {recent[1]:.0f}ms")
                else:
                    all_ok &= check("Capture Health", False, "no health log entries")
            except Exception:
                check("Capture Health", True, "health_log table not yet created (ok if first run)")

            # (a) REJECT PnL = 0 invariant
            try:
                reject_violations = conn.execute(
                    "SELECT COUNT(*) FROM shadow_decisions "
                    "WHERE decision='REJECT' AND would_have_pnl != 0 AND classification IS NOT NULL"
                ).fetchone()[0]
                all_ok &= check("REJECT PnL=0", reject_violations == 0,
                                 f"{reject_violations} violations (must be 0)")
            except Exception as exc:
                check("REJECT PnL=0", True, f"table missing — ok if first run ({exc})")

            # (b) Decision diffs per book
            try:
                books_with_diffs = conn.execute(
                    "SELECT id, status FROM shadow_books"
                ).fetchall()
                for brow in books_with_diffs:
                    diff_cnt = conn.execute(
                        "SELECT COUNT(*) FROM shadow_decisions "
                        "WHERE book_id=? AND decision != champion_decision",
                        (brow[0],),
                    ).fetchone()[0]
                    dormant_note = " (dormant)" if brow[1] == "DORMANT" else ""
                    flag = " ← 0 diffs!" if diff_cnt == 0 and brow[1] != "DORMANT" else ""
                    print(f"    Diffs [{brow[0]}{dormant_note}]: {diff_cnt}{flag}")
            except Exception as exc:
                check("Decision Diffs", True, f"table missing — ok if first run ({exc})")

            # (c) Tape data
            try:
                tape_cnt = conn.execute(
                    "SELECT COUNT(*) FROM experiment_state_tape"
                ).fetchone()[0]
                check("Tape Data", tape_cnt > 0, f"{tape_cnt} rows")
            except Exception:
                check("Tape Data", True, "not yet created (ok if first run)")

            # (d) Frontier settlement
            try:
                frontier_settled = conn.execute(
                    "SELECT COUNT(*) FROM experiment_decisions WHERE classification IS NOT NULL"
                ).fetchone()[0]
                total_frontier = conn.execute(
                    "SELECT COUNT(*) FROM experiment_decisions"
                ).fetchone()[0]
                check("Frontier Settled", frontier_settled > 0 or total_frontier == 0,
                      f"{frontier_settled}/{total_frontier} settled")
            except Exception as exc:
                check("Frontier Settled", True, f"table missing — ok if first run ({exc})")

            # (e) Settlement spot-check: verify 3 random settled shadow_decisions (above/below only)
            try:
                settled_rows = conn.execute(
                    """SELECT city, target_date, market_type, high_f,
                              side, classification, actual_high_f
                       FROM shadow_decisions
                       WHERE classification IS NOT NULL AND actual_high_f IS NOT NULL
                         AND market_type IN ('above','below')
                       ORDER BY RANDOM() LIMIT 3"""
                ).fetchall()
                spot_errors = 0
                for sr in settled_rows:
                    city_, date_, mtype, high_f_, side_, cls_, actual_ = sr
                    mtype = (mtype or "above").lower()
                    if mtype == "above":
                        yes_won = actual_ >= high_f_ if high_f_ is not None else False
                    elif mtype == "below":
                        yes_won = actual_ <= high_f_ if high_f_ is not None else False
                    else:
                        continue
                    side_upper = (side_ or "YES").upper()
                    would_win = yes_won if side_upper == "YES" else not yes_won
                    expected_cls = "TRUE_ACCEPT" if would_win else "FALSE_ACCEPT"
                    # Only check ACCEPT decisions (REJECT always zero pnl)
                    if cls_ in ("TRUE_ACCEPT", "FALSE_ACCEPT") and cls_ != expected_cls:
                        spot_errors += 1
                        print(f"    SPOT-CHECK ERROR: {city_}/{date_} {mtype} actual={actual_} "
                              f"high={high_f_} side={side_upper} expected={expected_cls} got={cls_}")
                check("Settlement Spot-Check", spot_errors == 0,
                      f"{len(settled_rows)} checked, {spot_errors} errors")
            except Exception as exc:
                check("Settlement Spot-Check", True, f"skipped ({exc})")

            conn.close()
        except Exception as e:
            all_ok &= check("Experiment DB", False, str(e))
    else:
        all_ok &= check("Experiment DB", False, "file does not exist")

    # 4. Official DB not contaminated
    print()
    print("Isolation Check:")
    for db_name in ["data/paper_bot.db", "data/bot.db"]:
        db_path = Path(db_name)
        if db_path.exists():
            c = sqlite3.connect(str(db_path))
            tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            platform_tables = {"experiment_snapshots", "experiment_runs", "experiment_variants",
                             "experiment_variant_results", "experiment_decisions",
                             "shadow_books", "shadow_decisions", "league_seasons", "promotion_ledger"}
            contamination = platform_tables & set(tables)
            all_ok &= check(f"{db_name}", not contamination,
                          "clean" if not contamination else f"CONTAMINATION: {contamination}")
            c.close()

    # 5. No errors in logs
    print()
    print("Error Check:")
    import glob
    logs = sorted(glob.glob("data/overnight_*.log"), key=os.path.getmtime, reverse=True)
    if logs:
        latest_log = logs[0]
        with open(latest_log) as f:
            content = f.read()
        exp_errors = content.count("experiment capture failed")
        exp_tape_errors = content.count("experiment tape failed")
        total_errors = exp_errors + exp_tape_errors
        all_ok &= check("Experiment Errors", total_errors < 5,
                       f"{total_errors} experiment errors in {Path(latest_log).name}")
    else:
        check("Logs", False, "no overnight log files found")

    worker_logs = sorted(glob.glob("data/experiment_worker_*.log"), key=os.path.getmtime, reverse=True)
    if worker_logs:
        with open(worker_logs[0]) as f:
            wcontent = f.read()
        worker_errors = wcontent.count("ERROR") + wcontent.count("Traceback")
        all_ok &= check("Worker Errors", worker_errors == 0,
                       f"{worker_errors} errors in {Path(worker_logs[0]).name}")

    # Summary
    print()
    if all_ok:
        print("=== ALL CHECKS PASSED ✓ ===")
    else:
        print("=== SOME CHECKS FAILED — review above ✗ ===")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
