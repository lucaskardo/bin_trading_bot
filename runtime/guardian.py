"""
Phase 4 — 100-year runtime guardian.

Data lifecycle, self-repair, graceful degradation, and monotonic heartbeat.
All public functions are safe to call from try/except — they never raise.
"""

from __future__ import annotations

import json
import sqlite3  # used only for type hints (sqlite3.Connection)
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Component health thresholds
# ---------------------------------------------------------------------------

_HEALTH_DEGRADED = 0.50   # below: level 1+
_HEALTH_CRITICAL = 0.20   # below: level 3 (no new positions)

# ---------------------------------------------------------------------------
# A. Data lifecycle
# ---------------------------------------------------------------------------

def archive_old_positions(
    conn: sqlite3.Connection,
    archive_dir: "str | Path",
    days: int = 90,
) -> int:
    """Archive closed positions older than `days` days to archive_dir as JSON.

    Removes archived rows from the DB. Returns count of archived rows.
    Never raises.
    """
    try:
        archive_dir = Path(archive_dir)
        archive_dir.mkdir(parents=True, exist_ok=True)

        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        terminal = ("'WON'", "'LOST'", "'EXITED_CONVERGENCE'",
                    "'EXITED_STOP'", "'EXITED_PRE_SETTLEMENT'")
        rows = conn.execute(
            f"""SELECT * FROM positions
               WHERE status IN ({','.join(terminal)})
                 AND closed_at < ?""",
            (cutoff,),
        ).fetchall()

        if not rows:
            return 0

        # Serialize to JSON
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        out_path = archive_dir / f"positions_{ts}.json"
        data = [dict(r) for r in rows]
        out_path.write_text(json.dumps(data, indent=2))

        # Delete from DB
        ids = [r["id"] for r in rows]
        conn.execute(
            f"DELETE FROM positions WHERE id IN ({','.join('?' * len(ids))})",
            ids,
        )
        conn.commit()
        return len(rows)
    except Exception:
        return 0


def archive_old_forecasts(
    conn: sqlite3.Connection,
    archive_dir: "str | Path",
    days: int = 30,
) -> int:
    """Archive forecasts older than `days` days to archive_dir as JSON.

    Removes archived rows from the DB. Returns count of archived rows.
    Never raises.
    """
    try:
        archive_dir = Path(archive_dir)
        archive_dir.mkdir(parents=True, exist_ok=True)

        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = conn.execute(
            "SELECT * FROM forecasts WHERE fetched_at < ?",
            (cutoff,),
        ).fetchall()

        if not rows:
            return 0

        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        out_path = archive_dir / f"forecasts_{ts}.json"
        data = [dict(r) for r in rows]
        out_path.write_text(json.dumps(data, indent=2))

        ids = [r["id"] for r in rows]
        conn.execute(
            f"DELETE FROM forecasts WHERE id IN ({','.join('?' * len(ids))})",
            ids,
        )
        conn.commit()
        return len(rows)
    except Exception:
        return 0


def vacuum_if_needed(
    conn: sqlite3.Connection,
    health_path: "str | Path",
    interval_days: int = 7,
) -> bool:
    """Run VACUUM if interval_days have passed since last vacuum.

    Tracks last vacuum time in health.json. Returns True if VACUUM ran.
    Never raises.
    """
    try:
        health_path = Path(health_path)
        data: dict = {}
        if health_path.exists():
            try:
                data = json.loads(health_path.read_text())
            except Exception:
                pass

        last_vacuum_str = data.get("last_vacuum")
        if last_vacuum_str:
            try:
                last = datetime.fromisoformat(last_vacuum_str)
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                elapsed = (datetime.now(timezone.utc) - last).total_seconds()
                if elapsed < interval_days * 86400:
                    return False  # Not due yet
            except Exception:
                pass  # Treat as overdue if parse fails

        conn.execute("VACUUM")
        conn.commit()

        data["last_vacuum"] = datetime.now(timezone.utc).isoformat()
        health_path.parent.mkdir(parents=True, exist_ok=True)
        health_path.write_text(json.dumps(data, indent=2))
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# B. Self-repair
# ---------------------------------------------------------------------------

def check_db_integrity(conn: sqlite3.Connection) -> bool:
    """Run PRAGMA quick_check. Returns True if DB is healthy. Never raises."""
    try:
        result = conn.execute("PRAGMA quick_check").fetchone()
        return result is not None and result[0] == "ok"
    except Exception:
        return False


def restore_from_backup(db_path: "str | Path") -> "Path | None":
    """Find the most-recent backup file and copy it over db_path.

    Returns the backup path used, or None if no backups exist. Never raises.
    """
    try:
        from state.db import _open_connection
        db_path = Path(db_path)
        pattern = f"{db_path.stem}_backup_*.db"
        backups = sorted(db_path.parent.glob(pattern))
        if not backups:
            return None
        latest = backups[-1]

        # Copy backup over the live DB using SQLite Online Backup API
        src = _open_connection(latest)
        try:
            dst = _open_connection(db_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()

        return latest
    except Exception:
        return None


def self_repair_cycle(
    db_path: "str | Path",
    health_path: "str | Path",
) -> bool:
    """Check DB integrity; restore from backup and log if corrupt.

    Returns True if repair was needed and performed. Never raises.
    """
    import sys
    try:
        from state.db import _open_connection
        db_path = Path(db_path)
        if not db_path.exists():
            return False

        conn = _open_connection(db_path)
        try:
            healthy = check_db_integrity(conn)
        finally:
            conn.close()

        if healthy:
            return False

        # Corruption detected — restore and log
        print("[SELF-REPAIR] DB integrity check failed — restoring from backup",
              file=sys.stderr)
        backup = restore_from_backup(db_path)
        if backup:
            print(f"[SELF-REPAIR] Restored from {backup}", file=sys.stderr)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# C. Graceful degradation cascade
# ---------------------------------------------------------------------------

def compute_degradation_level(health_scores: dict[str, float]) -> int:
    """Compute degradation level from component health scores.

    Level 0: all healthy (>= 0.5)
    Level 1: exactly 1 component < 0.5 (but all >= 0.2)
    Level 2: 2+ components < 0.5 (but none < 0.2)
    Level 3: any component < 0.2 (critical)

    Returns 0, 1, 2, or 3.
    """
    if not health_scores:
        return 0

    n_critical = sum(1 for v in health_scores.values() if v < _HEALTH_CRITICAL)
    if n_critical >= 1:
        return 3

    n_degraded = sum(1 for v in health_scores.values() if v < _HEALTH_DEGRADED)
    if n_degraded >= 2:
        return 2
    if n_degraded == 1:
        return 1
    return 0


def get_size_multiplier(level: int) -> float:
    """Return portfolio-wide size multiplier for the given degradation level.

    Level 0 → 1.0 (full size)
    Level 1 → 0.5 (50% — one component degraded)
    Level 2 → 0.25 (25% — two+ components degraded)
    Level 3 → 0.0 (no new positions — critical state)
    """
    return {0: 1.0, 1: 0.5, 2: 0.25, 3: 0.0}.get(level, 0.0)


# ---------------------------------------------------------------------------
# D. Monotonic heartbeat
# ---------------------------------------------------------------------------

def write_heartbeat(
    health_path: "str | Path",
    cycle_number: int,
    extra: "dict | None" = None,
) -> None:
    """Update health.json with the current cycle_number (monotonic).

    Merges into existing health.json — never overwrites unrelated keys.
    Enforces monotonicity: cycle_number will not decrease.
    Never raises.
    """
    try:
        health_path = Path(health_path)
        data: dict = {}
        if health_path.exists():
            try:
                data = json.loads(health_path.read_text())
            except Exception:
                pass

        # Enforce monotonicity
        existing = data.get("cycle_number", 0)
        new_number = max(int(existing), int(cycle_number))

        data["cycle_number"] = new_number
        data["last_cycle_at"] = datetime.now(timezone.utc).isoformat()
        if extra:
            data.update(extra)

        health_path.parent.mkdir(parents=True, exist_ok=True)
        health_path.write_text(json.dumps(data, indent=2))
    except Exception:
        pass


def read_heartbeat(health_path: "str | Path") -> dict[str, Any]:
    """Read health.json and return as dict. Returns {} on error. Never raises."""
    try:
        hp = Path(health_path)
        if hp.exists():
            return json.loads(hp.read_text())
    except Exception:
        pass
    return {}


def check_heartbeat_staleness(
    health_path: "str | Path",
    max_seconds: float = 300.0,
) -> bool:
    """Return True if the last heartbeat is older than max_seconds.

    Also returns True if health.json is missing or unreadable. Never raises.
    """
    try:
        data = read_heartbeat(health_path)
        ts_str = data.get("last_cycle_at")
        if not ts_str:
            return True  # No timestamp → treat as stale
        ts = datetime.fromisoformat(ts_str)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - ts).total_seconds()
        return elapsed > max_seconds
    except Exception:
        return True
