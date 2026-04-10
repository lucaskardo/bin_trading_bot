"""
Experiment platform — Context Atlas (Phase 4).

Organises frontier outcomes by context dimensions.
"""

from __future__ import annotations

import itertools
import sqlite3
from datetime import datetime, timezone
from typing import Any

from shared.params import Params


# ---------------------------------------------------------------------------
# Dimension functions (row dict → str)
# ---------------------------------------------------------------------------

def regime_dim(row: dict) -> str:
    return row.get("regime", "unknown") or "unknown"


def cluster_dim(row: dict, params: Params | None = None) -> str:
    params = params or Params()
    city = row.get("city", "")
    for cluster_name, cities in params.clusters.items():
        if city in cities:
            return cluster_name
    return "unknown"


def season_dim(row: dict) -> str:
    target_date = row.get("target_date", "")
    try:
        month = int(target_date[5:7])
    except (ValueError, IndexError, TypeError):
        return "unknown"
    if month in (12, 1, 2):
        return "winter"
    if month in (3, 4, 5):
        return "spring"
    if month in (6, 7, 8):
        return "summer"
    return "fall"


def lead_hours_dim(row: dict) -> str:
    lead = row.get("lead_hours")
    if lead is None:
        return "unknown"
    lead = float(lead)
    if lead < 6:
        return "ultra_short"
    if lead < 12:
        return "short"
    if lead < 24:
        return "medium"
    if lead < 48:
        return "long"
    return "distant"


def edge_dim(row: dict) -> str:
    edge = row.get("executable_edge") or row.get("edge")
    if edge is None:
        return "unknown"
    edge = float(edge)
    if edge < 0.03:
        return "tiny"
    if edge < 0.06:
        return "small"
    if edge < 0.10:
        return "medium"
    return "large"


_DIMS = {
    "regime": regime_dim,
    "cluster": cluster_dim,
    "season": season_dim,
    "lead_hours": lead_hours_dim,
    "edge": edge_dim,
}


def tag_context(row: dict, params: Params | None = None) -> dict[str, str]:
    return {
        "regime": regime_dim(row),
        "cluster": cluster_dim(row, params),
        "season": season_dim(row),
        "lead_hours": lead_hours_dim(row),
        "edge": edge_dim(row),
    }


# ---------------------------------------------------------------------------
# Table init
# ---------------------------------------------------------------------------

_ATLAS_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS experiment_context_atlas (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        context_key   TEXT UNIQUE,
        n_decisions   INTEGER,
        n_accepts     INTEGER,
        n_rejects     INTEGER,
        accept_win_rate  REAL,
        reject_would_have_won_rate REAL,
        avg_pnl_accepted  REAL,
        avg_pnl_missed    REAL,
        sample_size   INTEGER,
        computed_at   TEXT
    );
"""


def init_atlas_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(_ATLAS_TABLE_SQL)
    conn.commit()


# ---------------------------------------------------------------------------
# Update atlas
# ---------------------------------------------------------------------------

def update_atlas(experiment_conn: sqlite3.Connection, min_sample: int = 5) -> int:
    """Aggregate settled decisions by single dims and 2-way combos.

    Returns the number of atlas rows written.
    """
    init_atlas_tables(experiment_conn)
    params = Params()

    # Fetch all settled decisions
    rows = experiment_conn.execute(
        """
        SELECT ed.*, es.regime
        FROM experiment_decisions ed
        LEFT JOIN experiment_snapshots es ON es.snapshot_id = ed.snapshot_id
        WHERE ed.classification IS NOT NULL
        """
    ).fetchall()
    if not rows:
        return 0

    row_dicts = [dict(r) for r in rows]
    now = datetime.now(timezone.utc).isoformat()
    written = 0

    # 1-dim and 2-dim combinations
    dim_names = list(_DIMS.keys())
    combos = list(itertools.chain(
        [(d,) for d in dim_names],
        itertools.combinations(dim_names, 2),
    ))

    for dim_combo in combos:
        # Group by this combo
        groups: dict[str, list[dict]] = {}
        for row in row_dicts:
            tagged = tag_context(row, params)
            key_parts = [f"{d}:{tagged[d]}" for d in dim_combo]
            key = "|".join(key_parts)
            groups.setdefault(key, []).append(row)

        for context_key, group in groups.items():
            if len(group) < min_sample:
                continue

            n_accepts = sum(1 for r in group if r["decision"] == "ACCEPT")
            n_rejects = sum(1 for r in group if r["decision"] == "REJECT")

            accept_wins = sum(1 for r in group if r["decision"] == "ACCEPT"
                              and r["classification"] in ("TRUE_ACCEPT",))
            reject_would_win = sum(1 for r in group if r["decision"] == "REJECT"
                                   and r["classification"] == "FALSE_REJECT")

            accept_win_rate = accept_wins / max(n_accepts, 1)
            reject_would_win_rate = reject_would_win / max(n_rejects, 1)

            pnl_accepted = [float(r["would_have_pnl"] or 0.0)
                            for r in group if r["decision"] == "ACCEPT"]
            pnl_missed = [float(r["would_have_pnl"] or 0.0)
                          for r in group if r["decision"] == "REJECT"
                          and r["classification"] == "FALSE_REJECT"]

            avg_pnl_accepted = sum(pnl_accepted) / max(len(pnl_accepted), 1)
            avg_pnl_missed = sum(pnl_missed) / max(len(pnl_missed), 1)

            experiment_conn.execute(
                """
                INSERT INTO experiment_context_atlas
                  (context_key, n_decisions, n_accepts, n_rejects,
                   accept_win_rate, reject_would_have_won_rate,
                   avg_pnl_accepted, avg_pnl_missed, sample_size, computed_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(context_key) DO UPDATE SET
                  n_decisions=excluded.n_decisions,
                  n_accepts=excluded.n_accepts,
                  n_rejects=excluded.n_rejects,
                  accept_win_rate=excluded.accept_win_rate,
                  reject_would_have_won_rate=excluded.reject_would_have_won_rate,
                  avg_pnl_accepted=excluded.avg_pnl_accepted,
                  avg_pnl_missed=excluded.avg_pnl_missed,
                  sample_size=excluded.sample_size,
                  computed_at=excluded.computed_at
                """,
                (
                    context_key, len(group), n_accepts, n_rejects,
                    accept_win_rate, reject_would_win_rate,
                    avg_pnl_accepted, avg_pnl_missed, len(group), now,
                ),
            )
            written += 1

    experiment_conn.commit()
    return written


def query_playbook(
    experiment_conn: sqlite3.Connection,
    context: dict[str, str],
    min_sample: int = 20,
) -> list[dict]:
    """Return atlas rows whose context_key matches any single dimension in context."""
    results = []
    for dim, val in context.items():
        key = f"{dim}:{val}"
        rows = experiment_conn.execute(
            "SELECT * FROM experiment_context_atlas "
            "WHERE context_key=? AND sample_size >= ?",
            (key, min_sample),
        ).fetchall()
        results.extend([dict(r) for r in rows])
    return results
