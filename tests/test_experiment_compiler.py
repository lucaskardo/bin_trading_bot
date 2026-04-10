"""Tests for the Policy Compiler (Phase 6)."""
import pytest
from datetime import datetime, timezone
from experiments.storage import init_experiment_db
from experiments.compiler import (
    init_compiler_tables,
    discover_candidates,
    rank_candidates,
    promote_candidate,
    compile_report,
    PROMOTION_STAGES,
)


def make_exp_db(tmp_path, name="exp.db"):
    path = tmp_path / name
    return init_experiment_db(path), path


def _insert_n_decisions(conn, n, reason="city_limit", classification="FALSE_REJECT",
                         decision="REJECT"):
    now = datetime.now(timezone.utc).isoformat()
    # Ensure snapshot exists
    conn.execute(
        """INSERT OR IGNORE INTO experiment_snapshots
           (snapshot_id, cycle_number, source_env, code_version, params_hash,
            params_json, markets_json, forecasts_summary_json, signals_json,
            official_orders_json, allocations_json, open_positions_json,
            bankroll, component_health_json, degradation_multiplier, regime,
            capture_scope, content_hash, created_at)
           VALUES ('snap1',1,'paper','test','test','{}','[]','[]','[]','[]','{}','[]',
                   1000.0,'{}',1.0,'STABLE','core_only','hash1',?)""",
        (now,),
    )
    for i in range(n):
        conn.execute(
            """INSERT INTO experiment_decisions
               (variant_id, run_id, snapshot_id, match_key, ticker, city, target_date,
                strategy_name, side, market_type, high_f, fair_value, market_price,
                edge, executable_edge, executable_price, confidence,
                decision, reason, size_usd, classification, would_have_pnl, outcome,
                settled_at, created_at)
               VALUES ('__official__','__official__','snap1',
                       ?,?,?,'2026-06-01','value_entry','YES','above',75.0,
                       0.55,0.45,0.10,0.09,0.46,0.8,?,?,?,?,50.0,1,?,?)""",
            (f"K{i}|value_entry|YES", f"TKR-{i}", f"NYC-{i}",
             decision, reason, 0.0 if decision == "REJECT" else 50.0,
             classification, now, now),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_discover_from_frontier(tmp_path):
    """30 decisions with 12 FALSE_REJECT for city_limit → candidate found."""
    exp_conn, _ = make_exp_db(tmp_path)
    _insert_n_decisions(exp_conn, 20, reason="city_limit", classification="FALSE_REJECT")
    _insert_n_decisions(exp_conn, 10, reason="city_limit", classification="TRUE_REJECT")

    candidates = discover_candidates(exp_conn)
    frontier_candidates = [c for c in candidates if c["source"] == "frontier"]
    assert len(frontier_candidates) >= 1
    city_limit = next((c for c in frontier_candidates if "city_limit" in c["description"]), None)
    assert city_limit is not None
    assert city_limit["effect_size"] > 0.30


def test_no_discovery_low_sample(tmp_path):
    """10 decisions → no frontier candidate (below 30 threshold)."""
    exp_conn, _ = make_exp_db(tmp_path)
    _insert_n_decisions(exp_conn, 10, reason="city_limit", classification="FALSE_REJECT")

    candidates = discover_candidates(exp_conn)
    frontier_candidates = [c for c in candidates if c["source"] == "frontier"]
    assert len(frontier_candidates) == 0


def test_rank(tmp_path):
    """3 candidates → correct descending order."""
    exp_conn, _ = make_exp_db(tmp_path)
    init_compiler_tables(exp_conn)
    now = datetime.now(timezone.utc).isoformat()

    for i, (score, sample) in enumerate([(0.9, 90), (0.3, 30), (0.6, 60)]):
        exp_conn.execute(
            "INSERT INTO experiment_policy_candidates "
            "(source, description, evidence_json, confidence_score, effect_size, sample_size, stage, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("test", f"cand_{i}", "{}", score, score, sample, "RESEARCH", now, now),
        )
    exp_conn.commit()

    ranked = rank_candidates(exp_conn)
    scores = [r["confidence_score"] for r in ranked]
    assert scores == sorted(scores, reverse=True)


def test_promote_forward(tmp_path):
    """RESEARCH→SHADOW→PAPER_CANARY succeeds."""
    exp_conn, _ = make_exp_db(tmp_path)
    init_compiler_tables(exp_conn)
    now = datetime.now(timezone.utc).isoformat()
    exp_conn.execute(
        "INSERT INTO experiment_policy_candidates "
        "(source, description, evidence_json, confidence_score, effect_size, sample_size, stage, created_at, updated_at) "
        "VALUES ('test', 'test', '{}', 0.5, 0.5, 30, 'RESEARCH', ?, ?)",
        (now, now),
    )
    exp_conn.commit()
    cid = exp_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    assert promote_candidate(exp_conn, cid, "SHADOW") is True
    assert promote_candidate(exp_conn, cid, "PAPER_CANARY") is True
    stage = exp_conn.execute(
        "SELECT stage FROM experiment_policy_candidates WHERE id=?", (cid,)
    ).fetchone()["stage"]
    assert stage == "PAPER_CANARY"


def test_promote_backward_fails(tmp_path):
    """SHADOW→RESEARCH returns False."""
    exp_conn, _ = make_exp_db(tmp_path)
    init_compiler_tables(exp_conn)
    now = datetime.now(timezone.utc).isoformat()
    exp_conn.execute(
        "INSERT INTO experiment_policy_candidates "
        "(source, description, evidence_json, confidence_score, effect_size, sample_size, stage, created_at, updated_at) "
        "VALUES ('test', 'test', '{}', 0.5, 0.5, 30, 'SHADOW', ?, ?)",
        (now, now),
    )
    exp_conn.commit()
    cid = exp_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    assert promote_candidate(exp_conn, cid, "RESEARCH") is False


def test_ready_for_review_stays_research(tmp_path):
    """Promoting to READY_FOR_REVIEW never writes to official promoted_params."""
    from tests.helpers.factories import make_db
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    init_compiler_tables(exp_conn)
    now = datetime.now(timezone.utc).isoformat()

    exp_conn.execute(
        "INSERT INTO experiment_policy_candidates "
        "(source, description, evidence_json, confidence_score, effect_size, sample_size, stage, created_at, updated_at) "
        "VALUES ('test', 'test', '{}', 0.9, 0.9, 100, 'RESEARCH', ?, ?)",
        (now, now),
    )
    exp_conn.commit()
    cid = exp_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Promote through all stages to READY_FOR_REVIEW
    for stage in ["SHADOW", "PAPER_CANARY", "CONTROLLED_ROLLOUT", "READY_FOR_REVIEW"]:
        promote_candidate(exp_conn, cid, stage)

    # Official DB should have zero promoted_params rows
    count = off_conn.execute("SELECT COUNT(*) FROM promoted_params").fetchone()[0]
    assert count == 0


def test_report(tmp_path):
    """Non-empty markdown with headers."""
    exp_conn, _ = make_exp_db(tmp_path)
    _insert_n_decisions(exp_conn, 30, reason="city_limit", classification="FALSE_REJECT")
    discover_candidates(exp_conn)
    report = compile_report(exp_conn)
    assert "# Experiment Policy Report" in report
    assert "RESEARCH" in report
