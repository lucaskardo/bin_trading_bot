"""
Experiment platform — storage layer.

Uses a physically separate DB (data/experiment_platform.db).
NEVER writes to paper_bot.db or bot.db.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import state.db as _state_db
from state.db import _open_connection as _open_db_connection
from experiments.types import (
    FrontierSnapshot,
    snapshot_to_dict,
    dict_to_snapshot,
    _dumps,
)

EXPERIMENT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "experiment_platform.db"
_PROD_EXPERIMENT_DB = EXPERIMENT_DB_PATH.resolve()

_local = threading.local()

_EXPERIMENT_TABLES_SQL = """
    CREATE TABLE IF NOT EXISTS experiment_snapshots (
        snapshot_id              TEXT PRIMARY KEY,
        cycle_number             INTEGER,
        source_env               TEXT,
        code_version             TEXT,
        params_hash              TEXT,
        params_json              TEXT,
        markets_json             TEXT,
        forecasts_summary_json   TEXT,
        signals_json             TEXT,
        official_orders_json     TEXT,
        allocations_json         TEXT,
        open_positions_json      TEXT,
        bankroll                 REAL,
        component_health_json    TEXT,
        degradation_multiplier   REAL,
        regime                   TEXT,
        capture_scope            TEXT DEFAULT 'core_only',
        content_hash             TEXT UNIQUE,
        created_at               TEXT
    );

    CREATE TABLE IF NOT EXISTS experiment_runs (
        run_id       TEXT PRIMARY KEY,
        snapshot_id  TEXT,
        name         TEXT,
        status       TEXT DEFAULT 'pending',
        trust_level  TEXT DEFAULT 'research' CHECK(trust_level = 'research'),
        created_at   TEXT,
        completed_at TEXT
    );

    CREATE TABLE IF NOT EXISTS experiment_variants (
        id                   INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id               TEXT,
        name                 TEXT,
        params_overrides_json TEXT,
        description          TEXT,
        hypothesis           TEXT
    );

    CREATE TABLE IF NOT EXISTS experiment_variant_results (
        id                    INTEGER PRIMARY KEY AUTOINCREMENT,
        variant_id            INTEGER,
        run_id                TEXT,
        snapshot_id           TEXT,
        signals_evaluated     INTEGER,
        trades_accepted       INTEGER,
        trades_rejected       INTEGER,
        total_edge            REAL,
        avg_edge              REAL,
        total_size_usd        REAL,
        rejection_breakdown_json TEXT,
        params_hash           TEXT,
        created_at            TEXT
    );

    CREATE TABLE IF NOT EXISTS experiment_decisions (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        variant_id        TEXT,
        run_id            TEXT,
        snapshot_id       TEXT,
        match_key         TEXT,
        ticker            TEXT,
        city              TEXT,
        target_date       TEXT,
        strategy_name     TEXT,
        side              TEXT,
        market_type       TEXT,
        high_f            REAL,
        low_f             REAL,
        fair_value        REAL,
        market_price      REAL,
        edge              REAL,
        executable_edge   REAL,
        executable_price  REAL,
        confidence        REAL,
        decision          TEXT,
        reason            TEXT,
        size_usd          REAL,
        official_decision TEXT,
        official_reason   TEXT,
        official_size_usd REAL,
        delta_vs_official TEXT,
        outcome           REAL,
        actual_high_f     REAL,
        would_have_pnl    REAL,
        classification    TEXT,
        settled_at        TEXT,
        created_at        TEXT
    );
"""


def _open_experiment_connection(path: Path) -> sqlite3.Connection:
    return _open_db_connection(path)


def get_experiment_connection(path: Optional[Path] = None) -> sqlite3.Connection:
    """Return a thread-local experiment DB connection.

    Raises RuntimeError in test mode when no explicit path is given —
    tests must always pass an explicit tmp_path to avoid touching production.
    """
    if _state_db._TESTING_MODE and path is None:
        raise RuntimeError(
            "Tests must not use the production experiment database. "
            "Pass an explicit path to get_experiment_connection()."
        )
    target = path or EXPERIMENT_DB_PATH
    attr = f"exp_conn_{str(target)}"
    if not hasattr(_local, attr) or getattr(_local, attr) is None:
        setattr(_local, attr, _open_experiment_connection(target))
    return getattr(_local, attr)


def init_experiment_db(path: Optional[Path] = None) -> sqlite3.Connection:
    """Create experiment tables (idempotent). Returns the connection."""
    conn = get_experiment_connection(path)
    conn.executescript(_EXPERIMENT_TABLES_SQL)
    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# CRUD helpers
# ---------------------------------------------------------------------------

def save_snapshot(conn: sqlite3.Connection, snap: FrontierSnapshot) -> None:
    """Insert snapshot; silently skip if content_hash already exists (dedup)."""
    d = snapshot_to_dict(snap)
    cols = ", ".join(d.keys())
    placeholders = ", ".join("?" * len(d))
    conn.execute(
        f"INSERT OR IGNORE INTO experiment_snapshots ({cols}) VALUES ({placeholders})",
        tuple(d.values()),
    )


def load_snapshot(conn: sqlite3.Connection, snapshot_id: str) -> Optional[FrontierSnapshot]:
    row = conn.execute(
        "SELECT * FROM experiment_snapshots WHERE snapshot_id=?", (snapshot_id,)
    ).fetchone()
    if row is None:
        return None
    return dict_to_snapshot(dict(row))


def list_snapshots(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT snapshot_id, cycle_number, source_env, regime, capture_scope, created_at "
        "FROM experiment_snapshots ORDER BY created_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def save_run(conn: sqlite3.Connection, run) -> str:
    """Insert an ExperimentRun and its variants. Returns run_id."""
    from experiments.types import ExperimentRun
    conn.execute(
        "INSERT OR IGNORE INTO experiment_runs (run_id, snapshot_id, name, status, trust_level, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (run.run_id, run.snapshot_id, run.name, run.status, run.trust_level, run.created_at),
    )
    for v in run.variants:
        conn.execute(
            "INSERT INTO experiment_variants (run_id, name, params_overrides_json, description, hypothesis) "
            "VALUES (?,?,?,?,?)",
            (run.run_id, v.name, _dumps(v.params_overrides), v.description, v.hypothesis),
        )
    return run.run_id


def update_run_status(conn: sqlite3.Connection, run_id: str, status: str) -> None:
    completed_at = datetime.now(timezone.utc).isoformat() if status in ("completed", "failed") else None
    conn.execute(
        "UPDATE experiment_runs SET status=?, completed_at=? WHERE run_id=?",
        (status, completed_at, run_id),
    )


def save_variant_result(conn: sqlite3.Connection, result: dict) -> None:
    cols = ", ".join(result.keys())
    placeholders = ", ".join("?" * len(result))
    conn.execute(
        f"INSERT INTO experiment_variant_results ({cols}) VALUES ({placeholders})",
        tuple(result.values()),
    )


def save_decision(conn: sqlite3.Connection, decision: dict) -> None:
    cols = ", ".join(decision.keys())
    placeholders = ", ".join("?" * len(decision))
    conn.execute(
        f"INSERT INTO experiment_decisions ({cols}) VALUES ({placeholders})",
        tuple(decision.values()),
    )
