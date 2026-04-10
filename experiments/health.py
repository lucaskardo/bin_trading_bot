"""
Experiment platform — Resilience Layer (Phase 3.5).

Self-healing, health monitoring, and overnight safety for the capture hook.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Module-level state: survives across cycles within a single process
# ---------------------------------------------------------------------------
_consecutive_failures: int = 0
_hook_disabled_until_cycle: int = 0
_MAX_CONSECUTIVE_FAILURES: int = 5
_REENABLE_AFTER_CYCLES: int = 10
_MAX_CAPTURE_MS: float = 500.0
_MAX_SIGNALS_PER_SNAPSHOT: int = 500


# ---------------------------------------------------------------------------
# Hook enable/disable logic
# ---------------------------------------------------------------------------

def is_hook_enabled(cycle_number: int) -> bool:
    """Return True if the capture hook should run this cycle."""
    global _consecutive_failures, _hook_disabled_until_cycle

    if _consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
        if _hook_disabled_until_cycle == 0:
            _hook_disabled_until_cycle = cycle_number + _REENABLE_AFTER_CYCLES
            print(
                f"[experiment] HOOK DISABLED — too many consecutive failures. "
                f"Re-enabling after {_REENABLE_AFTER_CYCLES} cycles.",
                file=sys.stderr,
            )
        if cycle_number < _hook_disabled_until_cycle:
            return False
        # Cooldown expired — re-enable
        _consecutive_failures = 0
        _hook_disabled_until_cycle = 0
        return True

    return True


def record_capture_success() -> None:
    """Reset consecutive failures counter on a successful capture."""
    global _consecutive_failures
    _consecutive_failures = 0


def record_capture_failure(error: Exception, cycle_number: int) -> None:
    """Increment failure counter and log; disable hook if threshold reached."""
    global _consecutive_failures
    _consecutive_failures += 1
    print(
        f"[experiment] capture failed ({_consecutive_failures}/{_MAX_CONSECUTIVE_FAILURES}): {error}",
        file=sys.stderr,
    )
    if _consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
        print(
            f"[experiment] HOOK DISABLED — too many consecutive failures. "
            f"Re-enabling after {_REENABLE_AFTER_CYCLES} cycles.",
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# DB self-healing
# ---------------------------------------------------------------------------

def self_heal_db(path: Path) -> Optional[sqlite3.Connection]:
    """Rename corrupt DB file and create a fresh one. Returns new connection or None."""
    from experiments.storage import _open_experiment_connection
    try:
        if path.exists():
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            backup = path.with_suffix(f".db.corrupt.{ts}")
            path.rename(backup)
            print(
                f"[experiment] corrupt DB detected, renamed to {backup.name}, creating fresh",
                file=sys.stderr,
            )
        from experiments.storage import init_experiment_db
        return init_experiment_db(path)
    except Exception as exc:
        print(f"[experiment] self_heal_db failed: {exc}", file=sys.stderr)
        return None


def safe_get_experiment_connection(path: Optional[Path] = None) -> Optional[sqlite3.Connection]:
    """Return experiment connection, self-healing on corruption."""
    from experiments.storage import (
        EXPERIMENT_DB_PATH,
        get_experiment_connection,
        init_experiment_db,
    )
    target = path or EXPERIMENT_DB_PATH
    try:
        conn = get_experiment_connection(target)
        # Quick sanity check
        conn.execute("SELECT 1")
        return conn
    except sqlite3.DatabaseError:
        return self_heal_db(target)
    except sqlite3.OperationalError as exc:
        print(f"[experiment] disk full or path error: {exc}", file=sys.stderr)
        return None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# DB verification
# ---------------------------------------------------------------------------

_REQUIRED_TABLES = {
    "experiment_snapshots",
    "experiment_runs",
    "experiment_variants",
    "experiment_variant_results",
    "experiment_decisions",
}


def verify_experiment_db(conn: sqlite3.Connection) -> tuple[bool, str]:
    """Check all required tables exist and are queryable."""
    try:
        existing = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        missing = _REQUIRED_TABLES - existing
        if missing:
            return False, f"missing tables: {sorted(missing)}"
        # Quick queryability check
        conn.execute("SELECT 1 FROM experiment_snapshots LIMIT 1")
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# Health status
# ---------------------------------------------------------------------------

def get_experiment_health_status(
    experiment_conn: sqlite3.Connection,
    cycle_number: int,
) -> dict:
    """Return a health status dict for the experiment platform."""
    global _consecutive_failures, _hook_disabled_until_cycle

    hook_enabled = is_hook_enabled(cycle_number)
    try:
        snap_count = experiment_conn.execute(
            "SELECT COUNT(*) FROM experiment_snapshots"
        ).fetchone()[0]
        latest_ts = experiment_conn.execute(
            "SELECT MAX(created_at) FROM experiment_snapshots"
        ).fetchone()[0]
        dec_count = experiment_conn.execute(
            "SELECT COUNT(*) FROM experiment_decisions"
        ).fetchone()[0]
        settled_count = experiment_conn.execute(
            "SELECT COUNT(*) FROM experiment_decisions WHERE classification IS NOT NULL"
        ).fetchone()[0]
    except Exception:
        snap_count = dec_count = settled_count = 0
        latest_ts = None

    status = "disabled" if not hook_enabled else (
        "degraded" if _consecutive_failures > 0 else "healthy"
    )

    return {
        "status": status,
        "snapshot_count": snap_count,
        "decision_count": dec_count,
        "settled_count": settled_count,
        "last_capture_at": latest_ts,
        "consecutive_failures": _consecutive_failures,
        "hook_enabled": hook_enabled,
    }


# ---------------------------------------------------------------------------
# Heartbeat writer
# ---------------------------------------------------------------------------

_HEALTH_LOG_SQL = """
    CREATE TABLE IF NOT EXISTS experiment_health_log (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        cycle_number  INTEGER,
        timestamp     TEXT,
        status        TEXT,
        capture_ms    REAL,
        snapshot_count INTEGER,
        error_text    TEXT
    );
"""


def write_experiment_heartbeat(
    experiment_conn: sqlite3.Connection,
    cycle_number: int,
    status: str,
    capture_ms: float,
    error_text: Optional[str] = None,
) -> None:
    """Write a heartbeat row and prune old entries."""
    try:
        experiment_conn.executescript(_HEALTH_LOG_SQL)
        snap_count = 0
        try:
            snap_count = experiment_conn.execute(
                "SELECT COUNT(*) FROM experiment_snapshots"
            ).fetchone()[0]
        except Exception:
            pass

        now = datetime.now(timezone.utc).isoformat()
        experiment_conn.execute(
            "INSERT INTO experiment_health_log "
            "(cycle_number, timestamp, status, capture_ms, snapshot_count, error_text) "
            "VALUES (?,?,?,?,?,?)",
            (cycle_number, now, status, capture_ms, snap_count, error_text),
        )
        # Prune: keep only last 1000 rows
        experiment_conn.execute(
            "DELETE FROM experiment_health_log WHERE id NOT IN "
            "(SELECT id FROM experiment_health_log ORDER BY id DESC LIMIT 1000)"
        )
        experiment_conn.commit()
    except Exception:
        pass  # heartbeat failures must never raise
