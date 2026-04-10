"""
Experiment platform — Policy Compiler (Phase 6).

Compiler outputs proposals only — never auto-promotes.
Final stage is READY_FOR_REVIEW, not PROMOTED.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

PROMOTION_STAGES = [
    "RESEARCH",
    "SHADOW",
    "PAPER_CANARY",
    "CONTROLLED_ROLLOUT",
    "READY_FOR_REVIEW",
    "REJECTED",
]


_COMPILER_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS experiment_policy_candidates (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        source           TEXT,
        description      TEXT,
        evidence_json    TEXT,
        confidence_score REAL,
        effect_size      REAL,
        sample_size      INTEGER,
        stage            TEXT DEFAULT 'RESEARCH',
        created_at       TEXT,
        updated_at       TEXT
    );
"""


def init_compiler_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(_COMPILER_TABLE_SQL)
    conn.commit()


def discover_candidates(experiment_conn: sqlite3.Connection) -> list[dict]:
    """Discover parameter adjustment candidates from frontier, atlas, and tape.

    Rules:
    - Frontier: gate with false_reject_rate > 0.30 AND sample >= 30
    - Atlas: context cell with accept_win_rate 15%+ above average AND sample >= 30
    - Tape: empirical edge decay differing 30%+ from configured → candidate

    Confidence score = min(1.0, sample/100) * |effect_size|
    """
    init_compiler_tables(experiment_conn)
    now = datetime.now(timezone.utc).isoformat()
    candidates = []

    # --- Frontier: gates with high false-reject rate ---
    try:
        rows = experiment_conn.execute(
            """
            SELECT reason,
                   SUM(CASE WHEN classification='FALSE_REJECT' THEN 1 ELSE 0 END) as fr,
                   SUM(CASE WHEN classification='TRUE_REJECT' THEN 1 ELSE 0 END) as tr,
                   COUNT(*) as total
            FROM experiment_decisions
            WHERE decision='REJECT' AND classification IS NOT NULL AND reason IS NOT NULL
            GROUP BY reason
            HAVING total >= 30
            """
        ).fetchall()
        for row in rows:
            fr_rate = row["fr"] / max(row["fr"] + row["tr"], 1)
            if fr_rate > 0.30:
                sample = row["total"]
                confidence = min(1.0, sample / 100.0) * fr_rate
                candidates.append({
                    "source": "frontier",
                    "description": f"Gate '{row['reason']}' has {fr_rate:.0%} false-reject rate",
                    "evidence_json": f'{{"gate": "{row["reason"]}", "false_reject_rate": {fr_rate:.4f}, "sample": {sample}}}',
                    "confidence_score": confidence,
                    "effect_size": fr_rate,
                    "sample_size": sample,
                    "stage": "RESEARCH",
                    "created_at": now,
                    "updated_at": now,
                })
    except Exception:
        pass

    # --- Atlas: context cells with high accept win rate ---
    try:
        avg_win_rate = experiment_conn.execute(
            "SELECT AVG(accept_win_rate) FROM experiment_context_atlas WHERE sample_size >= 30"
        ).fetchone()[0] or 0.5
        rows = experiment_conn.execute(
            "SELECT context_key, accept_win_rate, sample_size "
            "FROM experiment_context_atlas "
            "WHERE sample_size >= 30 AND accept_win_rate >= ?",
            (avg_win_rate + 0.15,),
        ).fetchall()
        for row in rows:
            effect = row["accept_win_rate"] - avg_win_rate
            sample = row["sample_size"]
            confidence = min(1.0, sample / 100.0) * effect
            candidates.append({
                "source": "atlas",
                "description": f"Context '{row['context_key']}' has {row['accept_win_rate']:.0%} win rate ({effect:.0%} above avg)",
                "evidence_json": f'{{"context_key": "{row["context_key"]}", "accept_win_rate": {row["accept_win_rate"]:.4f}, "avg_win_rate": {avg_win_rate:.4f}}}',
                "confidence_score": confidence,
                "effect_size": effect,
                "sample_size": sample,
                "stage": "RESEARCH",
                "created_at": now,
                "updated_at": now,
            })
    except Exception:
        pass

    # --- Tape: edge decay divergence ---
    try:
        from experiments.tape import compute_edge_decay_curves
        curves = compute_edge_decay_curves(experiment_conn, min_samples=30)
        # Compare empirical mean edge vs Params default thresholds
        from shared.params import Params
        params = Params()
        threshold_by_bucket = {
            "short": params.medium_settlement_edge,
            "medium": params.medium_settlement_edge,
            "long": params.min_executable_edge,
            "distant": params.min_executable_edge,
        }
        for bucket, mean_edges in curves.items():
            mean_edge = mean_edges[0]
            threshold = threshold_by_bucket.get(bucket, params.min_executable_edge)
            if threshold > 0:
                divergence = abs(mean_edge - threshold) / threshold
                if divergence >= 0.30:
                    sample = 30  # min_samples used for curves
                    confidence = min(1.0, sample / 100.0) * divergence
                    candidates.append({
                        "source": "tape",
                        "description": f"Lead bucket '{bucket}' empirical mean edge {mean_edge:.3f} diverges {divergence:.0%} from threshold {threshold:.3f}",
                        "evidence_json": f'{{"bucket": "{bucket}", "empirical_edge": {mean_edge:.4f}, "threshold": {threshold:.4f}, "divergence": {divergence:.4f}}}',
                        "confidence_score": confidence,
                        "effect_size": divergence,
                        "sample_size": sample,
                        "stage": "RESEARCH",
                        "created_at": now,
                        "updated_at": now,
                    })
    except Exception:
        pass

    # Insert all candidates
    for c in candidates:
        experiment_conn.execute(
            "INSERT INTO experiment_policy_candidates "
            "(source, description, evidence_json, confidence_score, effect_size, sample_size, stage, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (c["source"], c["description"], c["evidence_json"],
             c["confidence_score"], c["effect_size"], c["sample_size"],
             c["stage"], c["created_at"], c["updated_at"]),
        )
    experiment_conn.commit()
    return candidates


def rank_candidates(conn: sqlite3.Connection) -> list[dict]:
    """Return candidates sorted by confidence_score descending."""
    rows = conn.execute(
        "SELECT * FROM experiment_policy_candidates ORDER BY confidence_score DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def promote_candidate(conn: sqlite3.Connection, candidate_id: int, to_stage: str) -> bool:
    """Advance a candidate forward in PROMOTION_STAGES, or to REJECTED from any stage.

    Returns False if the transition is invalid (backward move).
    NEVER writes to official DB.
    """
    row = conn.execute(
        "SELECT stage FROM experiment_policy_candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    if row is None:
        return False

    current_stage = row["stage"]

    if to_stage == "REJECTED":
        conn.execute(
            "UPDATE experiment_policy_candidates SET stage=?, updated_at=? WHERE id=?",
            (to_stage, datetime.now(timezone.utc).isoformat(), candidate_id),
        )
        conn.commit()
        return True

    if to_stage not in PROMOTION_STAGES or current_stage not in PROMOTION_STAGES:
        return False

    current_idx = PROMOTION_STAGES.index(current_stage)
    target_idx = PROMOTION_STAGES.index(to_stage)

    if target_idx <= current_idx:
        return False  # backward move not allowed

    conn.execute(
        "UPDATE experiment_policy_candidates SET stage=?, updated_at=? WHERE id=?",
        (to_stage, datetime.now(timezone.utc).isoformat(), candidate_id),
    )
    conn.commit()
    return True


def compile_report(conn: sqlite3.Connection) -> str:
    """Generate a markdown summary of candidates by stage."""
    init_compiler_tables(conn)
    rows = rank_candidates(conn)
    if not rows:
        return "# Experiment Policy Report\n\nNo candidates found.\n"

    lines = ["# Experiment Policy Report\n"]
    by_stage: dict[str, list[dict]] = {}
    for r in rows:
        by_stage.setdefault(r["stage"], []).append(r)

    for stage in PROMOTION_STAGES:
        items = by_stage.get(stage, [])
        if not items:
            continue
        lines.append(f"\n## {stage} ({len(items)} candidates)\n")
        for c in items:
            lines.append(
                f"- [{c['source'].upper()}] {c['description']}  \n"
                f"  confidence={c['confidence_score']:.3f}, sample={c['sample_size']}\n"
            )

    return "\n".join(lines)
