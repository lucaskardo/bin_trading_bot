"""
Single source of truth for system mutation auditing.
Every action that mutates system state calls write_audit_event().
The log is append-only. Audit failures NEVER raise — never block an action because audit failed.
"""

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional


def init_audit_table(conn: sqlite3.Connection) -> None:
    """Idempotent table + index creation."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS system_audit_log (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp       TEXT NOT NULL,
            actor           TEXT NOT NULL,
            action          TEXT NOT NULL,
            target_type     TEXT,
            target_id       TEXT,
            before_value    TEXT,
            after_value     TEXT,
            reason          TEXT,
            request_id      TEXT,
            actor_ip        TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON system_audit_log(timestamp);
        CREATE INDEX IF NOT EXISTS idx_audit_action ON system_audit_log(action);
        CREATE INDEX IF NOT EXISTS idx_audit_target ON system_audit_log(target_type, target_id);
    """)
    conn.commit()


def write_audit_event(
    conn: sqlite3.Connection,
    actor: str,
    action: str,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    before_value: Any = None,
    after_value: Any = None,
    reason: Optional[str] = None,
    request_id: Optional[str] = None,
    actor_ip: Optional[str] = None,
) -> int:
    """Write one audit row. Never raises. Returns row id, or -1 on failure."""
    try:
        init_audit_table(conn)
        conn.execute(
            """INSERT INTO system_audit_log
               (timestamp, actor, action, target_type, target_id,
                before_value, after_value, reason, request_id, actor_ip)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                datetime.now(timezone.utc).isoformat(),
                actor, action, target_type, target_id,
                json.dumps(before_value, default=str) if before_value is not None else None,
                json.dumps(after_value, default=str) if after_value is not None else None,
                reason, request_id, actor_ip,
            ),
        )
        conn.commit()
        return conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    except Exception:
        import sys
        print(f"[audit] WARNING: failed to write audit row for {actor}/{action}", file=sys.stderr)
        return -1
