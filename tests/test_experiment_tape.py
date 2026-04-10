"""Tests for the State Tape (Phase 5)."""
import pytest
from experiments.storage import init_experiment_db
from experiments.tape import (
    init_tape_tables,
    build_tape_entry,
    record_tape_snapshot,
    analyze_timing,
    compute_edge_decay_curves,
    find_revision_impacts,
)
from tests.helpers.factories import make_db


def make_exp_db(tmp_path, name="exp.db"):
    path = tmp_path / name
    return init_experiment_db(path), path


def _make_entry(ticker="TKR-NYC", city="NYC", target_date="2026-06-01",
                executable_edge=0.09, consensus_f=75.0, lead_hours=24.0):
    return {
        "ticker": ticker,
        "city": city,
        "target_date": target_date,
        "strategy_name": "value_entry",
        "fair_value": 0.55,
        "market_price": 0.45,
        "edge": executable_edge + 0.01,
        "executable_edge": executable_edge,
        "consensus_f": consensus_f,
        "agreement": 0.5,
        "n_models": 3,
        "lead_hours": lead_hours,
        "market_type": "above",
        "high_f": 75.0,
        "side": "YES",
        "regime": "STABLE",
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_record_and_retrieve(tmp_path):
    exp_conn, _ = make_exp_db(tmp_path)
    init_tape_tables(exp_conn)

    for i in range(5):
        entry = _make_entry()
        entry["cycle_number"] = i + 1
        record_tape_snapshot(exp_conn, "TKR-NYC", i + 1, entry)
    exp_conn.commit()

    rows = exp_conn.execute(
        "SELECT * FROM experiment_state_tape WHERE opportunity_id='TKR-NYC' ORDER BY cycle_number"
    ).fetchall()
    assert len(rows) == 5
    assert rows[0]["cycle_number"] == 1
    assert rows[4]["cycle_number"] == 5


def test_build_tape_entry_valid():
    entry = build_tape_entry(_make_entry())
    assert entry is not None
    assert entry["ticker"] == "TKR-NYC"
    assert entry["city"] == "NYC"
    assert entry["target_date"] == "2026-06-01"


def test_build_tape_entry_invalid():
    """Empty ticker → returns None (guard)."""
    assert build_tape_entry({"ticker": "", "city": "NYC", "target_date": "2026-06-01"}) is None
    assert build_tape_entry({"ticker": "T1", "city": "", "target_date": "2026-06-01"}) is None
    assert build_tape_entry({"ticker": "T1", "city": "NYC", "target_date": ""}) is None
    assert build_tape_entry({}) is None


def test_analyze_timing_traded(tmp_path):
    """Declining edge; was_traded at index 2; optimal=0; timing_cost=edges[0]-edges[2]."""
    exp_conn, _ = make_exp_db(tmp_path)
    init_tape_tables(exp_conn)

    edges = [0.15, 0.12, 0.09, 0.06, 0.03]
    for i, e in enumerate(edges):
        entry = _make_entry(executable_edge=e)
        record_tape_snapshot(exp_conn, "TKR-TEST", i + 1, entry)
    exp_conn.commit()

    # Mark cycle 3 (index 2) as traded
    exp_conn.execute(
        "UPDATE experiment_state_tape SET was_traded=1 WHERE opportunity_id='TKR-TEST' AND cycle_number=3"
    )
    exp_conn.commit()

    result = analyze_timing(exp_conn, "TKR-TEST")
    assert result is not None
    assert result["actual_entry"] == 2      # index in list
    assert result["optimal_entry"] == 0     # highest edge
    assert result["timing_cost"] == pytest.approx(0.15 - 0.09)


def test_analyze_timing_not_traded(tmp_path):
    exp_conn, _ = make_exp_db(tmp_path)
    init_tape_tables(exp_conn)

    for i in range(3):
        record_tape_snapshot(exp_conn, "TKR-TEST", i + 1, _make_entry(executable_edge=0.10 - i * 0.02))
    exp_conn.commit()

    result = analyze_timing(exp_conn, "TKR-TEST")
    assert result is not None
    assert result["actual_entry"] is None


def test_insufficient_data(tmp_path):
    """Single entry → None (need >= 2 snapshots)."""
    exp_conn, _ = make_exp_db(tmp_path)
    init_tape_tables(exp_conn)
    record_tape_snapshot(exp_conn, "TKR-ONE", 1, _make_entry())
    exp_conn.commit()
    assert analyze_timing(exp_conn, "TKR-ONE") is None


def test_edge_decay_curves(tmp_path):
    """60 entries across lead buckets → curves for buckets with >=30."""
    exp_conn, _ = make_exp_db(tmp_path)
    init_tape_tables(exp_conn)

    # Insert 35 long entries and 35 distant entries
    for i in range(35):
        e = _make_entry(lead_hours=30.0, executable_edge=0.08)  # long bucket
        record_tape_snapshot(exp_conn, f"TKR-{i}-LONG", i, e)
        e2 = _make_entry(lead_hours=60.0, executable_edge=0.06)  # distant bucket
        record_tape_snapshot(exp_conn, f"TKR-{i}-DIST", i, e2)
    exp_conn.commit()

    curves = compute_edge_decay_curves(exp_conn, min_samples=30)
    assert "long" in curves
    assert "distant" in curves
    # ultra_short not present (0 samples)
    assert "ultra_short" not in curves


def test_revision_impact(tmp_path):
    """Consensus jumps 72→75.5 → detected as revision impact."""
    exp_conn, _ = make_exp_db(tmp_path)
    init_tape_tables(exp_conn)

    e1 = _make_entry(consensus_f=72.0)
    e2 = _make_entry(consensus_f=75.5)
    record_tape_snapshot(exp_conn, "TKR-REV", 1, e1)
    record_tape_snapshot(exp_conn, "TKR-REV", 2, e2)
    exp_conn.commit()

    impacts = find_revision_impacts(exp_conn, min_delta_f=1.0)
    assert len(impacts) == 1
    assert impacts[0]["delta_f"] == pytest.approx(3.5)


def test_tape_in_experiment_db_only(tmp_path):
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    init_tape_tables(exp_conn)

    off_tables = {r[0] for r in off_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    assert "experiment_state_tape" not in off_tables
