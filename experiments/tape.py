"""
Experiment platform — State Tape (Phase 5).

Records how opportunities evolve over time. Uses ticker as opportunity_id
(unique per Polymarket market).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional


_TAPE_FIELDS = (
    "fair_value", "market_price", "edge", "executable_edge",
    "consensus_f", "agreement", "n_models", "lead_hours",
    "city", "target_date", "market_type", "high_f", "side",
    "ticker", "strategy_name",
)


_TAPE_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS experiment_state_tape (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        opportunity_id  TEXT NOT NULL,
        cycle_number    INTEGER,
        fair_value      REAL,
        market_price    REAL,
        edge            REAL,
        executable_edge REAL,
        consensus_f     REAL,
        agreement       REAL,
        n_models        INTEGER,
        lead_hours      REAL,
        city            TEXT,
        target_date     TEXT,
        market_type     TEXT,
        high_f          REAL,
        side            TEXT,
        ticker          TEXT,
        strategy_name   TEXT,
        regime          TEXT,
        was_traded      INTEGER DEFAULT 0,
        extra_json      TEXT,
        created_at      TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_tape_opportunity_id
        ON experiment_state_tape(opportunity_id);
"""


def init_tape_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(_TAPE_TABLE_SQL)
    conn.commit()


def build_tape_entry(signal_dict: dict) -> Optional[dict]:
    """Extract tape fields from a signal dict.

    Returns None if ticker/city/target_date are missing (guard).
    """
    ticker = signal_dict.get("ticker") or ""
    city = signal_dict.get("city") or ""
    target_date = signal_dict.get("target_date") or ""

    if not (ticker and city and target_date):
        return None

    entry = {field: signal_dict.get(field) for field in _TAPE_FIELDS}
    return entry


def record_tape_snapshot(
    experiment_conn: sqlite3.Connection,
    opportunity_id: str,
    cycle_number: int,
    entry: dict,
) -> None:
    """Insert one tape snapshot row."""
    now = datetime.now(timezone.utc).isoformat()
    regime = entry.get("regime", "unknown")
    experiment_conn.execute(
        """
        INSERT INTO experiment_state_tape
          (opportunity_id, cycle_number, fair_value, market_price, edge, executable_edge,
           consensus_f, agreement, n_models, lead_hours, city, target_date, market_type,
           high_f, side, ticker, strategy_name, regime, created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            opportunity_id,
            cycle_number,
            entry.get("fair_value"),
            entry.get("market_price"),
            entry.get("edge"),
            entry.get("executable_edge"),
            entry.get("consensus_f"),
            entry.get("agreement"),
            entry.get("n_models"),
            entry.get("lead_hours"),
            entry.get("city"),
            entry.get("target_date"),
            entry.get("market_type"),
            entry.get("high_f"),
            entry.get("side"),
            entry.get("ticker"),
            entry.get("strategy_name"),
            regime,
            now,
        ),
    )


def analyze_timing(
    conn: sqlite3.Connection,
    opportunity_id: str,
) -> Optional[dict]:
    """Analyse edge trajectory for an opportunity.

    Returns None if fewer than 2 snapshots.
    """
    rows = conn.execute(
        "SELECT cycle_number, executable_edge, was_traded "
        "FROM experiment_state_tape "
        "WHERE opportunity_id=? ORDER BY cycle_number ASC",
        (opportunity_id,),
    ).fetchall()

    if len(rows) < 2:
        return None

    edges = [float(r["executable_edge"] or 0.0) for r in rows]
    traded_indices = [i for i, r in enumerate(rows) if r["was_traded"]]

    actual_entry = traded_indices[0] if traded_indices else None
    optimal_entry = edges.index(max(edges)) if edges else None
    timing_cost = (
        edges[optimal_entry] - edges[actual_entry]
        if actual_entry is not None and optimal_entry is not None
        else None
    )

    return {
        "opportunity_id": opportunity_id,
        "snapshot_count": len(rows),
        "edges": edges,
        "actual_entry": actual_entry,
        "optimal_entry": optimal_entry,
        "timing_cost": timing_cost,
    }


def compute_edge_decay_curves(
    conn: sqlite3.Connection,
    min_samples: int = 30,
) -> dict[str, list[float]]:
    """Compute mean edge by lead_hours bucket, requiring min_samples per bucket."""
    rows = conn.execute(
        "SELECT lead_hours, executable_edge FROM experiment_state_tape "
        "WHERE lead_hours IS NOT NULL AND executable_edge IS NOT NULL"
    ).fetchall()

    def _lead_bucket(lead: float) -> str:
        if lead < 6:
            return "ultra_short"
        if lead < 12:
            return "short"
        if lead < 24:
            return "medium"
        if lead < 48:
            return "long"
        return "distant"

    buckets: dict[str, list[float]] = {}
    for row in rows:
        b = _lead_bucket(float(row["lead_hours"]))
        buckets.setdefault(b, []).append(float(row["executable_edge"]))

    return {
        bucket: [sum(vals) / len(vals)]
        for bucket, vals in buckets.items()
        if len(vals) >= min_samples
    }


def find_revision_impacts(
    conn: sqlite3.Connection,
    min_delta_f: float = 1.0,
) -> list[dict]:
    """Find opportunities with large consensus temperature jumps."""
    rows = conn.execute(
        "SELECT opportunity_id, cycle_number, consensus_f "
        "FROM experiment_state_tape "
        "WHERE consensus_f IS NOT NULL ORDER BY opportunity_id, cycle_number"
    ).fetchall()

    impacts = []
    prev: dict[str, tuple[int, float]] = {}

    for row in rows:
        oid = row["opportunity_id"]
        cycle = row["cycle_number"]
        c_f = float(row["consensus_f"])

        if oid in prev:
            prev_cycle, prev_f = prev[oid]
            delta = abs(c_f - prev_f)
            if delta >= min_delta_f:
                impacts.append({
                    "opportunity_id": oid,
                    "cycle_from": prev_cycle,
                    "cycle_to": cycle,
                    "consensus_from": prev_f,
                    "consensus_to": c_f,
                    "delta_f": delta,
                })

        prev[oid] = (cycle, c_f)

    return impacts
