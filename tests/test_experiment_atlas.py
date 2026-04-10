"""Tests for the Context Atlas (Phase 4)."""
import pytest
from dataclasses import asdict
from datetime import datetime, timezone

from strategies.base import Signal
from shared.params import Params
from experiments.storage import init_experiment_db
from experiments.atlas import (
    tag_context,
    season_dim,
    lead_hours_dim,
    cluster_dim,
    update_atlas,
    query_playbook,
    init_atlas_tables,
)
from tests.helpers.factories import make_db


def make_exp_db(tmp_path, name="exp.db"):
    path = tmp_path / name
    return init_experiment_db(path), path


def _ensure_snapshot(conn, snapshot_id: str, regime: str = "STABLE") -> None:
    """Insert a minimal snapshot row for FK/JOIN purposes (idempotent)."""
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT OR IGNORE INTO experiment_snapshots
          (snapshot_id, cycle_number, source_env, code_version, params_hash,
           params_json, markets_json, forecasts_summary_json, signals_json,
           official_orders_json, allocations_json, open_positions_json,
           bankroll, component_health_json, degradation_multiplier, regime,
           capture_scope, content_hash, created_at)
        VALUES (?,1,'paper','test','test','{}','[]','[]','[]','[]','{}','[]',
                1000.0,'{}',1.0,?,
                'core_only',?,?)
        """,
        (snapshot_id, regime, f"hash_{snapshot_id}", now),
    )
    conn.commit()


def _insert_decision(conn, **kwargs):
    """Insert a settled decision row for atlas testing."""
    regime = kwargs.pop("regime", "STABLE")
    snapshot_id = kwargs.get("snapshot_id", "snap1")
    _ensure_snapshot(conn, snapshot_id, regime)

    defaults = {
        "variant_id": "__official__",
        "run_id": "__official__",
        "snapshot_id": snapshot_id,
        "match_key": "TKR|value_entry|YES",
        "ticker": "TKR",
        "city": "NYC",
        "target_date": "2026-01-15",
        "strategy_name": "value_entry",
        "side": "YES",
        "market_type": "above",
        "high_f": 75.0,
        "low_f": None,
        "fair_value": 0.55,
        "market_price": 0.45,
        "edge": 0.10,
        "executable_edge": 0.08,
        "executable_price": 0.46,
        "confidence": 0.8,
        "decision": "ACCEPT",
        "reason": None,
        "size_usd": 50.0,
        "classification": "TRUE_ACCEPT",
        "would_have_pnl": 60.0,
        "actual_high_f": 78.0,
        "outcome": 1,
        "settled_at": datetime.now(timezone.utc).isoformat(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    defaults.update(kwargs)
    cols = ", ".join(defaults.keys())
    placeholders = ", ".join("?" * len(defaults))
    conn.execute(
        f"INSERT INTO experiment_decisions ({cols}) VALUES ({placeholders})",
        tuple(defaults.values()),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Dimension tests
# ---------------------------------------------------------------------------

def test_tag_context():
    row = {"city": "NYC", "target_date": "2026-01-15", "executable_edge": 0.08,
           "regime": "STABLE", "lead_hours": 20.0}
    ctx = tag_context(row)
    assert ctx["cluster"] == "northeast"
    assert ctx["season"] == "winter"
    assert ctx["regime"] == "STABLE"
    assert ctx["lead_hours"] == "medium"
    assert ctx["edge"] == "medium"


def test_all_seasons():
    months = {
        "2026-12-01": "winter",
        "2026-01-15": "winter",
        "2026-02-28": "winter",
        "2026-03-01": "spring",
        "2026-04-15": "spring",
        "2026-05-31": "spring",
        "2026-06-01": "summer",
        "2026-07-04": "summer",
        "2026-08-31": "summer",
        "2026-09-01": "fall",
        "2026-10-15": "fall",
        "2026-11-30": "fall",
    }
    for date, expected in months.items():
        assert season_dim({"target_date": date}) == expected, f"Failed for {date}"


def test_lead_hours_boundaries():
    assert lead_hours_dim({"lead_hours": 5.9}) == "ultra_short"
    assert lead_hours_dim({"lead_hours": 6.0}) == "short"
    assert lead_hours_dim({"lead_hours": 11.9}) == "short"
    assert lead_hours_dim({"lead_hours": 12.0}) == "medium"
    assert lead_hours_dim({"lead_hours": 23.9}) == "medium"
    assert lead_hours_dim({"lead_hours": 24.0}) == "long"
    assert lead_hours_dim({"lead_hours": 47.9}) == "long"
    assert lead_hours_dim({"lead_hours": 48.0}) == "distant"


def test_cluster_mapping():
    params = Params()
    assert cluster_dim({"city": "NYC"}, params) == "northeast"
    assert cluster_dim({"city": "LA"}, params) == "west_us"
    assert cluster_dim({"city": "SEO"}, params) == "east_asia"
    assert cluster_dim({"city": "UNKNOWN_CITY"}, params) == "unknown"


# ---------------------------------------------------------------------------
# Atlas update tests
# ---------------------------------------------------------------------------

def _insert_n_decisions(conn, n, regime="STABLE", city="NYC", target_date="2026-01-15",
                         executable_edge=0.08, classification="TRUE_ACCEPT", decision="ACCEPT",
                         reason=None):
    snap_id = f"snap-{regime}-{city}"
    for i in range(n):
        _insert_decision(conn, ticker=f"TKR-{i}-{regime}-{city}",
                         match_key=f"TKR-{i}-{regime}-{city}|value_entry|YES",
                         snapshot_id=snap_id,
                         regime=regime, city=city, target_date=target_date,
                         executable_edge=executable_edge,
                         classification=classification, decision=decision, reason=reason)


def test_update_single_dim(tmp_path):
    """40 decisions across 2 regimes → atlas rows with correct counts."""
    exp_conn, _ = make_exp_db(tmp_path)
    _insert_n_decisions(exp_conn, 20, regime="STABLE")
    _insert_n_decisions(exp_conn, 20, regime="VOLATILE")

    written = update_atlas(exp_conn)
    assert written > 0

    # regime:STABLE should have 20 decisions
    row = exp_conn.execute(
        "SELECT sample_size FROM experiment_context_atlas WHERE context_key='regime:STABLE'"
    ).fetchone()
    assert row is not None
    assert row["sample_size"] == 20


def test_update_pair_dims(tmp_path):
    """50 decisions → pair entries exist."""
    exp_conn, _ = make_exp_db(tmp_path)
    _insert_n_decisions(exp_conn, 50, regime="STABLE", city="NYC")

    update_atlas(exp_conn)

    # Should have a pair entry for regime+cluster
    rows = exp_conn.execute(
        "SELECT context_key FROM experiment_context_atlas WHERE context_key LIKE '%|%'"
    ).fetchall()
    assert len(rows) > 0


def test_playbook_min_sample(tmp_path):
    """Below min_sample → empty; at min_sample → results."""
    exp_conn, _ = make_exp_db(tmp_path)
    _insert_n_decisions(exp_conn, 10, regime="STABLE")
    update_atlas(exp_conn)

    assert query_playbook(exp_conn, {"regime": "STABLE"}, min_sample=20) == []
    _insert_n_decisions(exp_conn, 15, regime="STABLE")  # total = 25
    update_atlas(exp_conn)
    results = query_playbook(exp_conn, {"regime": "STABLE"}, min_sample=20)
    assert len(results) > 0


def test_atlas_in_experiment_db_only(tmp_path):
    """Official DB has no atlas tables."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    init_atlas_tables(exp_conn)

    off_tables = {r[0] for r in off_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    assert "experiment_context_atlas" not in off_tables
