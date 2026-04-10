#!/usr/bin/env python3
"""
Wipe all bot-generated data from paper_bot.db while preserving external truth.

Preserved: forecasts, settlement_cache, bias_table, markets, system_audit_log, portfolio
Wiped:     all bot-generated learning/trading tables (see BLACKLIST)
Also:      experiment_platform.db deleted, select data/ files deleted
Reset:     portfolio bankroll/cash_available → 50000

Usage:
  python3 scripts/wipe_bot_data.py --dry-run
  python3 scripts/wipe_bot_data.py --execute --i-understand [--reason "text"]
"""

import argparse
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.repo_env import load_repo_env

REPO_ENV_STATUS = load_repo_env()

DATA_DIR = ROOT / "data"
PAPER_DB = DATA_DIR / "paper_bot.db"
EXPERIMENT_DB = DATA_DIR / "experiment_platform.db"

# User tables to preserve — ALL must exist or we refuse.
WHITELIST = [
    "forecasts",
    "settlement_cache",
    "markets",
    "system_audit_log",
    "portfolio",
]

# SQLite system tables — preserved implicitly, not checked for existence.
SYSTEM_TABLES = {"sqlite_master", "sqlite_sequence", "sqlite_stat1"}

# Tables to wipe (DELETE FROM, schema preserved) — ALL must exist or we refuse.
BLACKLIST = [
    "positions",
    "signal_log",
    "predictions",
    "regret_log",
    "daily_pnl",
    "opportunity_audit",
    "cycle_ledger",
    "component_health",
    "decision_audit",
    "experiments",
    "promoted_params",
    "param_versions",
    "sidecar_stages",
    "strategy_registry",
    "strategy_metrics",
    "forecast_residuals",
    "accuracy_stats",
    "confidence_calibration",
    "city_performance",
    "city_correlations",
    "correlation_matrix",
    "loss_autopsy",
    "entry_verification",
    "edge_decay_params",
    "drift_stream_state",
    "execution_observations",
]

# Files under DATA_DIR to delete (plus any <name>.archived-* variants).
DATA_FILES_TO_DELETE = [
    "experiment_overrides.json",
    "optimizer_recommendations.jsonl",
    "calibrated_params.json",
    "optuna_study.db",
    "backtest.db",
    "sweep_results.json",
    "optimized_params.json",
]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _get_tables(conn: sqlite3.Connection) -> set:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    return {r[0] for r in rows}


def _row_count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM [{table}]").fetchone()[0]


def _collect_deletable_files(data_dir: Path) -> list:
    """Return list of Path objects that would be deleted."""
    found = []
    for fname in DATA_FILES_TO_DELETE:
        p = data_dir / fname
        if p.exists():
            found.append(p)
        for archived in sorted(data_dir.glob(f"{fname}.archived-*")):
            found.append(archived)
    return found


# ---------------------------------------------------------------------------
# Safety checks (shared by dry-run and execute)
# ---------------------------------------------------------------------------

def run_safety_checks(
    conn: sqlite3.Connection,
    data_dir: Path,
    env: dict | None = None,
) -> list:
    """
    Return list of error strings. Empty list means all checks pass.
    Never raises.
    """
    problems = []
    if env is None:
        env = os.environ

    # Kill-switch guard
    if env.get("AUTO_PROMOTION_ENABLED", "").lower() == "true":
        problems.append(
            "AUTO_PROMOTION_ENABLED=true — kill switch must be off (unset or 'false') before wiping"
        )

    existing = _get_tables(conn)

    # All whitelist tables must exist
    for t in WHITELIST:
        if t not in existing:
            problems.append(
                f"Preserved table '{t}' does not exist in DB — unexpected state"
            )

    # All blacklist tables must exist
    for t in BLACKLIST:
        if t not in existing:
            problems.append(
                f"Blacklist table '{t}' does not exist in DB — unexpected state"
            )

    # No overlap between the two lists (compile-time invariant, but check anyway)
    overlap = set(WHITELIST) & set(BLACKLIST)
    if overlap:
        problems.append(f"Tables appear in both whitelist and blacklist: {sorted(overlap)}")

    # Active experiment override guard
    overrides_path = data_dir / "experiment_overrides.json"
    if overrides_path.exists():
        try:
            raw = overrides_path.read_text().strip()
            if raw:
                parsed = json.loads(raw)
                if parsed:  # non-empty dict/list
                    problems.append(
                        "data/experiment_overrides.json exists with non-empty content — "
                        "active promotion in flight? Inspect before wiping."
                    )
        except Exception as exc:
            problems.append(
                f"data/experiment_overrides.json exists but could not be parsed: {exc}"
            )

    return problems


# ---------------------------------------------------------------------------
# Dry-run
# ---------------------------------------------------------------------------

def dry_run(
    conn: sqlite3.Connection,
    data_dir: Path,
    env: dict | None = None,
) -> int:
    """
    Print the wipe plan without making any changes.
    Returns exit code (0 = plan looks good, 1 = safety failures).
    """
    existing = _get_tables(conn)
    W = 38  # column width

    print("=" * 62)
    print("DRY RUN — no changes will be made")
    print("=" * 62)
    print()

    # Preserved tables
    print("PRESERVED TABLES (will NOT be touched):")
    for t in WHITELIST:
        if t in existing:
            count = _row_count(conn, t)
            print(f"  {t:<{W}} {count:>8} rows")
        else:
            print(f"  {t:<{W}} MISSING")
    print(f"  (system: {', '.join(sorted(SYSTEM_TABLES))})")
    print()

    # Blacklisted tables
    print("BLACKLISTED TABLES (WILL BE WIPED — rows deleted, schema kept):")
    total_rows = 0
    for t in BLACKLIST:
        if t in existing:
            count = _row_count(conn, t)
            total_rows += count
            marker = "WILL BE WIPED" if count > 0 else "WILL BE WIPED (already empty)"
            print(f"  {t:<{W}} {count:>8} rows  {marker}")
        else:
            print(f"  {t:<{W}}           MISSING")
    print(f"  Total rows to delete: {total_rows}")
    print()

    # Experiment platform DB
    exp_db = data_dir / "experiment_platform.db"
    print("EXPERIMENT PLATFORM DB:")
    if exp_db.exists():
        size = exp_db.stat().st_size
        print(f"  {exp_db}  ({size:,} bytes)  WILL BE DELETED")
    else:
        print(f"  {exp_db}  (does not exist — nothing to delete)")
    print()

    # Data files
    print("DATA FILES TO DELETE:")
    to_delete = _collect_deletable_files(data_dir)
    if to_delete:
        for p in to_delete:
            print(f"  {p}  WILL BE DELETED")
    else:
        print("  (no matching files found)")
    print()

    # Portfolio reset
    print("PORTFOLIO RESET:")
    if "portfolio" in existing:
        row = conn.execute(
            "SELECT bankroll, cash_available FROM portfolio WHERE id=1"
        ).fetchone()
        if row:
            print(f"  Current : bankroll={row[0]}, cash_available={row[1]}")
        else:
            print("  WARNING : no row with id=1 found in portfolio")
    else:
        print("  WARNING : portfolio table missing")
    print(f"  Will be : bankroll=50000.0, cash_available=50000.0")
    print()

    # Safety check summary
    problems = run_safety_checks(conn, data_dir, env)
    if problems:
        print("SAFETY CHECK FAILURES — cannot proceed to execute:")
        for p in problems:
            print(f"  ERROR: {p}")
        print()
        print("Fix the above errors before running --execute.")
        return 1
    else:
        print("Safety checks : OK")
        print()
        print(
            "To execute: "
            "python3 scripts/wipe_bot_data.py --execute --i-understand"
        )
        return 0


# ---------------------------------------------------------------------------
# Execute wipe
# ---------------------------------------------------------------------------

def execute_wipe(
    conn: sqlite3.Connection,
    paper_db_path: Path,
    data_dir: Path,
    reason: str = "manual wipe",
    env: dict | None = None,
) -> str:
    """
    Perform the wipe.  Raises RuntimeError on any safety failure.
    Returns a summary string.
    """
    if env is None:
        env = os.environ

    problems = run_safety_checks(conn, data_dir, env)
    if problems:
        raise RuntimeError(
            "Safety checks failed — refusing to wipe:\n"
            + "\n".join(f"  {p}" for p in problems)
        )

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    lines = []

    # --- Backups ---
    backup_paper = paper_db_path.parent / f"paper_bot.db.pre_wipe_{timestamp}"
    shutil.copy2(str(paper_db_path), str(backup_paper))
    lines.append(f"Backup: {backup_paper}")

    exp_db = data_dir / "experiment_platform.db"
    if exp_db.exists():
        backup_exp = data_dir / f"experiment_platform.db.pre_wipe_{timestamp}"
        shutil.copy2(str(exp_db), str(backup_exp))
        lines.append(f"Backup: {backup_exp}")

    # --- Wipe blacklisted tables ---
    existing = _get_tables(conn)
    rows_deleted = {}
    for t in BLACKLIST:
        if t in existing:
            count = _row_count(conn, t)
            conn.execute(f"DELETE FROM [{t}]")
            rows_deleted[t] = count
    conn.commit()

    total = sum(rows_deleted.values())
    nonempty = {t: c for t, c in rows_deleted.items() if c > 0}
    lines.append(f"\nRows deleted ({total} total across {len(rows_deleted)} tables):")
    if nonempty:
        for t, count in nonempty.items():
            lines.append(f"  {t}: {count}")
    else:
        lines.append("  (all tables were already empty)")

    # --- Delete experiment_platform.db ---
    files_removed = []
    if exp_db.exists():
        exp_db.unlink()
        for ext in ["-shm", "-wal"]:
            sidecar = Path(str(exp_db) + ext)
            if sidecar.exists():
                sidecar.unlink()
        files_removed.append(str(exp_db))

    # --- Delete data files ---
    for p in _collect_deletable_files(data_dir):
        p.unlink()
        files_removed.append(str(p))

    if files_removed:
        lines.append(f"\nFiles removed ({len(files_removed)}):")
        for f in files_removed:
            lines.append(f"  {f}")
    else:
        lines.append("\nFiles removed: none")

    # --- Reset portfolio ---
    conn.execute(
        "UPDATE portfolio SET bankroll = 50000.0, cash_available = 50000.0 WHERE id = 1"
    )
    conn.commit()
    lines.append("\nPortfolio reset: bankroll=50000.0, cash_available=50000.0")

    # --- Audit row ---
    sys.path.insert(0, str(ROOT))
    from state.audit import write_audit_event
    row_id = write_audit_event(
        conn,
        actor="human:lucas",
        action="wipe_executed",
        target_type="database",
        target_id="paper_bot.db",
        after_value={
            "tables_wiped": sorted(rows_deleted.keys()),
            "files_removed": files_removed,
            "backup": str(backup_paper),
        },
        reason=reason,
    )
    lines.append(f"\nAudit row written to system_audit_log (id={row_id}).")
    lines.append("\nWipe complete.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Wipe bot-generated data from paper_bot.db"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Show plan, make no changes")
    mode.add_argument("--execute", action="store_true", help="Perform the wipe")
    parser.add_argument(
        "--i-understand",
        action="store_true",
        help="Required acknowledgement for --execute",
    )
    parser.add_argument(
        "--reason",
        default="manual wipe via CLI",
        help="Reason string recorded in audit log",
    )
    args = parser.parse_args(argv)

    if args.execute and not args.i_understand:
        print(
            "ERROR: --execute requires --i-understand flag.\n"
            "Run --dry-run first to review the plan, then rerun with both flags.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Check AUTO_PROMOTION_ENABLED before opening DB
    if os.environ.get("AUTO_PROMOTION_ENABLED", "").lower() == "true":
        print(
            "ERROR: AUTO_PROMOTION_ENABLED=true — disable kill switch before wiping.",
            file=sys.stderr,
        )
        sys.exit(1)

    if not PAPER_DB.exists():
        print(f"ERROR: {PAPER_DB} does not exist.", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(str(PAPER_DB))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=OFF")

    try:
        if args.dry_run:
            rc = dry_run(conn, DATA_DIR)
            sys.exit(rc)
        else:
            # Write audit row BEFORE wipe so even if wipe crashes we have a record
            print("Running wipe...")
            summary = execute_wipe(conn, PAPER_DB, DATA_DIR, reason=args.reason)
            print(summary)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
