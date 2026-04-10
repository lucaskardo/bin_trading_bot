"""
Cycle provenance: generate IDs, hash params, create/close cycle_ledger rows.
"""

import hashlib
import json
import uuid
import subprocess
from dataclasses import asdict
from datetime import datetime, timezone


def generate_cycle_id() -> str:
    return uuid.uuid4().hex[:16]


def generate_signal_uid() -> str:
    return uuid.uuid4().hex[:12]


def params_hash(params) -> str:
    d = asdict(params)
    return hashlib.sha256(
        json.dumps(d, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]


def code_version() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL
        ).decode().strip()[:12]
    except Exception:
        return "unknown"


def create_cycle(conn, run_type: str, params, cycle_number=None) -> str:
    """Insert an 'open' row into cycle_ledger and return cycle_id."""
    cycle_id = generate_cycle_id()
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE cycle_ledger SET status='interrupted', ended_at=?, error_text=COALESCE(error_text, ?) "
        "WHERE run_type=? AND status='open'",
        (now, 'superseded by subsequent cycle start', run_type),
    )
    conn.execute(
        "INSERT INTO cycle_ledger "
        "(cycle_id, cycle_number, run_type, status, code_version, params_hash, params_snapshot, started_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            cycle_id,
            cycle_number,
            run_type,
            "open",
            code_version(),
            params_hash(params),
            json.dumps(asdict(params), default=str),
            now,
        ),
    )
    conn.commit()
    return cycle_id


def close_cycle(conn, cycle_id: str, status: str = "closed", error_text=None) -> None:
    """Update cycle_ledger to closed/failed. Called ONCE in a finally block."""
    conn.execute(
        "UPDATE cycle_ledger SET status=?, ended_at=?, error_text=? WHERE cycle_id=?",
        (status, datetime.now(timezone.utc).isoformat(), error_text, cycle_id),
    )
    conn.commit()


    # TEMPORARY: NULL included for backward compat. TARGET: explicit inclusion only.
def learning_source_filter(col_prefix: str = "") -> str:
    """SQL fragment: include rows where source_env is NULL, 'paper', or 'live'."""
    p = f"{col_prefix}." if col_prefix else ""
    return f"({p}source_env IS NULL OR {p}source_env IN ('paper','live'))"
