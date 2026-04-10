"""Integration tests for the full experiment platform pipeline (Phase 6)."""
import pytest
import json
from dataclasses import asdict
from datetime import datetime, timezone

from strategies.base import Signal
from shared.params import Params
from strategy_router.selector import select_signals
from experiments.types import ExperimentVariant, build_frontier_snapshot
from experiments.storage import init_experiment_db, save_snapshot
from experiments.engine import FrontierEvaluator
from experiments.frontier import record_frontier_decisions, settle_frontier_decisions
from experiments.atlas import update_atlas, init_atlas_tables
from experiments.tape import init_tape_tables, record_tape_snapshot, build_tape_entry
from experiments.compiler import discover_candidates, rank_candidates, compile_report
from tests.helpers.factories import make_db, make_settlement


def make_exp_db(tmp_path, name="exp.db"):
    path = tmp_path / name
    return init_experiment_db(path), path


def _make_signal(city, ticker, edge=0.09):
    return Signal(
        strategy_name="value_entry",
        market_id=f"mkt-{ticker}",
        ticker=ticker,
        source="kalshi",
        city=city,
        target_date="2026-06-01",
        market_type="above",
        high_f=75.0,
        market_price=0.45,
        fair_value=0.55,
        executable_price=0.51,
        edge=edge + 0.01,
        executable_edge=edge,
        confidence=0.8,
        effective_prob=0.6,
        effective_price=0.51,
        effective_edge=edge,
        side="YES",
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_full_pipeline(tmp_path):
    """snapshot → evaluator(2 variants) → frontier → settle → atlas → tape → candidates → report."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    params = Params()
    signals = [_make_signal(c, f"TKR-{c}") for c in ["NYC", "LA", "CHI"]]
    signal_dicts = [asdict(s) for s in signals]
    allocations = {"value_entry": 500.0}

    official_orders_raw = select_signals(signals, allocations, [], 1000.0, params,
                                          paper_mode=True, component_health={},
                                          degradation_multiplier=1.0)
    official_orders = [
        {"signal": asdict(o["signal"]), "size_usd": o.get("size_usd", 0.0),
         "reason_skipped": o.get("reason_skipped"), "signal_uid": None}
        for o in official_orders_raw
    ]

    snap = build_frontier_snapshot(
        cycle_number=1, source_env="paper", params=params,
        markets=[{"ticker": s.ticker, "city": s.city} for s in signals],
        forecasts_summary=[], signals=signal_dicts, official_orders=official_orders,
        allocations=allocations, open_positions=[], bankroll=1000.0,
        component_health={}, degradation_multiplier=1.0, regime="STABLE",
    )
    save_snapshot(exp_conn, snap)
    exp_conn.commit()

    # Evaluator with 2 variants
    evaluator = FrontierEvaluator(exp_conn)
    evaluator.run(snap, [
        ExperimentVariant("v1", {}),
        ExperimentVariant("v2", {"round_trip_safety_factor": 2.0}),
    ], run_name="integration_test")

    # Frontier
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    # Settle
    for city in ["NYC", "LA", "CHI"]:
        make_settlement(off_conn, city=city, target_date="2026-06-01", actual_high_f=80.0)
    settle_frontier_decisions(exp_conn, off_conn)

    # Atlas
    init_atlas_tables(exp_conn)
    update_atlas(exp_conn)

    # Tape
    init_tape_tables(exp_conn)
    for s in signals:
        entry = build_tape_entry(asdict(s))
        if entry:
            entry["regime"] = "STABLE"
            entry["cycle_number"] = 1
            record_tape_snapshot(exp_conn, s.ticker, 1, entry)
    exp_conn.commit()

    # Compiler
    discover_candidates(exp_conn)
    report = compile_report(exp_conn)

    assert "# Experiment Policy Report" in report
    # No errors raised — pipeline completed successfully


def test_official_db_untouched(tmp_path):
    """After full pipeline, official DB has zero experiment platform rows."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    signals = [_make_signal("NYC", "TKR-NYC")]
    signal_dicts = [asdict(s) for s in signals]
    params = Params()
    allocations = {"value_entry": 500.0}
    official_orders_raw = select_signals(signals, allocations, [], 1000.0, params,
                                          paper_mode=True, component_health={},
                                          degradation_multiplier=1.0)
    official_orders = [
        {"signal": asdict(o["signal"]), "size_usd": o.get("size_usd", 0.0),
         "reason_skipped": o.get("reason_skipped"), "signal_uid": None}
        for o in official_orders_raw
    ]
    snap = build_frontier_snapshot(
        cycle_number=1, source_env="paper", params=params,
        markets=[{"ticker": s.ticker, "city": s.city} for s in signals],
        forecasts_summary=[], signals=signal_dicts, official_orders=official_orders,
        allocations=allocations, open_positions=[], bankroll=1000.0,
        component_health={}, degradation_multiplier=1.0, regime="STABLE",
    )
    save_snapshot(exp_conn, snap)
    exp_conn.commit()

    evaluator = FrontierEvaluator(exp_conn)
    evaluator.run(snap, [ExperimentVariant("v1", {})], run_name="isolation")

    platform_tables = {
        "experiment_snapshots", "experiment_runs", "experiment_variants",
        "experiment_variant_results", "experiment_decisions",
        "experiment_context_atlas", "experiment_state_tape",
        "experiment_policy_candidates", "experiment_health_log",
    }
    off_tables = {r[0] for r in off_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    contamination = platform_tables & off_tables
    assert not contamination, f"Official DB contaminated: {contamination}"


def test_metadata_complete(tmp_path):
    """Every experiment_decisions row has snapshot_id, variant_id, match_key, run_id."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    signals = [_make_signal("NYC", "TKR-NYC")]
    signal_dicts = [asdict(s) for s in signals]
    params = Params()
    allocations = {"value_entry": 500.0}
    official_orders_raw = select_signals(signals, allocations, [], 1000.0, params,
                                          paper_mode=True, component_health={},
                                          degradation_multiplier=1.0)
    official_orders = [
        {"signal": asdict(o["signal"]), "size_usd": o.get("size_usd", 0.0),
         "reason_skipped": o.get("reason_skipped"), "signal_uid": None}
        for o in official_orders_raw
    ]
    snap = build_frontier_snapshot(
        cycle_number=1, source_env="paper", params=params,
        markets=[{"ticker": s.ticker, "city": s.city} for s in signals],
        forecasts_summary=[], signals=signal_dicts, official_orders=official_orders,
        allocations=allocations, open_positions=[], bankroll=1000.0,
        component_health={}, degradation_multiplier=1.0, regime="STABLE",
    )
    save_snapshot(exp_conn, snap)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    evaluator = FrontierEvaluator(exp_conn)
    evaluator.run(snap, [ExperimentVariant("v1", {})], run_name="meta_test")

    rows = exp_conn.execute("SELECT * FROM experiment_decisions").fetchall()
    assert len(rows) > 0
    for row in rows:
        assert row["snapshot_id"] is not None
        assert row["variant_id"] is not None
        assert row["match_key"] is not None and "|" in row["match_key"]
        assert row["run_id"] is not None

    # All runs must have trust_level='research'
    runs = exp_conn.execute("SELECT trust_level FROM experiment_runs").fetchall()
    assert all(r["trust_level"] == "research" for r in runs)


def test_match_key_not_index(tmp_path):
    """experiment_decisions rows have match_key containing ticker, not sequential integers."""
    exp_conn, _ = make_exp_db(tmp_path)
    signals = [_make_signal("NYC", "TKR-NYC"), _make_signal("LA", "TKR-LA")]
    signal_dicts = [asdict(s) for s in signals]
    params = Params()
    allocations = {"value_entry": 500.0}
    official_orders_raw = select_signals(signals, allocations, [], 1000.0, params,
                                          paper_mode=True, component_health={},
                                          degradation_multiplier=1.0)
    official_orders = [
        {"signal": asdict(o["signal"]), "size_usd": o.get("size_usd", 0.0),
         "reason_skipped": o.get("reason_skipped"), "signal_uid": None}
        for o in official_orders_raw
    ]
    snap = build_frontier_snapshot(
        cycle_number=1, source_env="paper", params=params,
        markets=[{"ticker": s.ticker, "city": s.city} for s in signals],
        forecasts_summary=[], signals=signal_dicts, official_orders=official_orders,
        allocations=allocations, open_positions=[], bankroll=1000.0,
        component_health={}, degradation_multiplier=1.0, regime="STABLE",
    )
    save_snapshot(exp_conn, snap)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    rows = exp_conn.execute("SELECT match_key FROM experiment_decisions").fetchall()
    for row in rows:
        # match_key must look like "TKR-NYC|value_entry|YES", not "0" or "1"
        assert "TKR-" in row["match_key"] or "|" in row["match_key"]
        try:
            int(row["match_key"])
            assert False, f"match_key is just an integer: {row['match_key']}"
        except ValueError:
            pass  # expected — not a plain integer


def test_cli_flags_parse():
    """argparse accepts all new experiment flags."""
    import subprocess, sys
    flags = ["--frontier-stats", "--atlas-update", "--tape-summary", "--policy-report"]
    # Just verify argparse doesn't exit with error on --help (which lists all flags)
    result = subprocess.run(
        [sys.executable, "main.py", "--help"],
        capture_output=True, text=True, cwd=".",
    )
    help_text = result.stdout + result.stderr
    for flag in flags:
        assert flag in help_text, f"Flag {flag} not in --help output"
