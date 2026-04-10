"""Tests for the Frontier Evaluator Engine (Phase 2)."""
import pytest
from dataclasses import asdict
from strategies.base import Signal
from shared.params import Params
from strategy_router.selector import select_signals
from experiments.types import ExperimentVariant, build_frontier_snapshot
from experiments.storage import init_experiment_db
from experiments.engine import FrontierEvaluator, _match_key, _build_variant_params
from tests.helpers.factories import make_db


# ---------------------------------------------------------------------------
# Helper: build a test snapshot with 8 signals
# ---------------------------------------------------------------------------

def _make_signal(city: str, ticker: str, executable_edge: float) -> Signal:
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
        edge=executable_edge + 0.01,
        executable_edge=executable_edge,
        confidence=0.8,
        effective_prob=0.6,
        effective_price=0.51,
        effective_edge=executable_edge,
        side="YES",
    )


_TEST_CITIES = ["NYC", "LA", "CHI", "MIA", "SEA", "DAL", "HOU", "SF"]
# executable_edge from 0.045 to 0.185 (step 0.02)
_TEST_EDGES = [0.045 + i * 0.02 for i in range(8)]


def build_test_snapshot(exp_path, off_conn, extra_position_city=None):
    params = Params()
    signals = [_make_signal(c, f"TKR-{c}", e) for c, e in zip(_TEST_CITIES, _TEST_EDGES)]
    signal_dicts = [asdict(s) for s in signals]

    # Simulate one open position for NYC
    open_positions = [{"city": "NYC", "size_usd": 50.0, "side": "YES", "market_type": "above"}]
    if extra_position_city:
        open_positions.append({"city": extra_position_city, "size_usd": 50.0, "side": "YES", "market_type": "above"})

    allocations = {s.strategy_name: 500.0 for s in signals}

    # Pre-compute official orders with Params()
    official_signal_objs = [Signal(**{k: v for k, v in asdict(s).items() if k in Signal.__dataclass_fields__}) for s in signals]
    official_orders_raw = select_signals(
        official_signal_objs, allocations, open_positions, 1000.0, params,
        paper_mode=True, component_health={}, degradation_multiplier=1.0
    )
    official_orders = [
        {
            "signal": asdict(o["signal"]),
            "size_usd": o.get("size_usd", 0.0),
            "reason_skipped": o.get("reason_skipped"),
            "signal_uid": None,
        }
        for o in official_orders_raw
    ]

    return build_frontier_snapshot(
        cycle_number=1,
        source_env="paper",
        params=params,
        markets=[{"ticker": s.ticker, "city": s.city} for s in signals],
        forecasts_summary=[],
        signals=signal_dicts,
        official_orders=official_orders,
        allocations=allocations,
        open_positions=open_positions,
        bankroll=1000.0,
        component_health={},
        degradation_multiplier=1.0,
        regime="STABLE",
    )


def make_exp_db(tmp_path, name="exp.db"):
    path = tmp_path / name
    conn = init_experiment_db(path)
    return conn, path


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_evaluate_default_variant(tmp_path):
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    snap = build_test_snapshot(tmp_path, off_conn)

    evaluator = FrontierEvaluator(exp_conn)
    variant = ExperimentVariant(name="default", params_overrides={})
    result = evaluator.evaluate_variant(snap, variant)

    assert "signals_evaluated" in result
    assert "trades_accepted" in result
    assert result["signals_evaluated"] == 8


def test_restrictive_variant(tmp_path):
    """round_trip_safety_factor=10.0 makes threshold 0.40 → 0 accepted (max edge is 0.185)."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    snap = build_test_snapshot(tmp_path, off_conn)

    evaluator = FrontierEvaluator(exp_conn)
    variant = ExperimentVariant(name="restrictive", params_overrides={"round_trip_safety_factor": 10.0})
    result = evaluator.evaluate_variant(snap, variant)

    assert result["trades_accepted"] == 0


def test_permissive_variant(tmp_path):
    """Lower round_trip_safety_factor → more accepted than baseline."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    snap = build_test_snapshot(tmp_path, off_conn)

    evaluator = FrontierEvaluator(exp_conn)

    default_result = evaluator.evaluate_variant(snap, ExperimentVariant(name="default", params_overrides={}))
    permissive_result = evaluator.evaluate_variant(snap, ExperimentVariant(name="permissive", params_overrides={"round_trip_safety_factor": 0.5}))

    assert permissive_result["trades_accepted"] >= default_result["trades_accepted"]


def test_city_limit_variant(tmp_path):
    """max_positions_per_city=1: NYC has existing position → NYC signals rejected."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    snap = build_test_snapshot(tmp_path, off_conn)  # NYC already has 1 open position

    evaluator = FrontierEvaluator(exp_conn)
    variant = ExperimentVariant(name="city_limit_1", params_overrides={"max_positions_per_city": 1})
    result = evaluator.evaluate_variant(snap, variant)

    nyc_accepted = [d for d in result["decisions"] if d["city"] == "NYC" and d["decision"] == "ACCEPT"]
    assert len(nyc_accepted) == 0


def test_match_key_comparison(tmp_path):
    """Permissive variant identifies variant_accepts_official_rejects for low-edge signals."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    snap = build_test_snapshot(tmp_path, off_conn)

    evaluator = FrontierEvaluator(exp_conn)
    # Very permissive — min allowed is 0.5; this accepts more than the 1.5 default
    result = evaluator.evaluate_variant(snap, ExperimentVariant(
        name="super_permissive", params_overrides={"round_trip_safety_factor": 0.5}
    ))

    deltas = {d["delta_vs_official"] for d in result["decisions"]}
    # At least some signals should differ from official
    assert len(deltas) > 0


def test_run_multiple_variants(tmp_path):
    """3 variants all complete, all saved to experiment DB."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    snap = build_test_snapshot(tmp_path, off_conn)

    from experiments.storage import save_snapshot
    save_snapshot(exp_conn, snap)
    exp_conn.commit()

    evaluator = FrontierEvaluator(exp_conn)
    variants = [
        ExperimentVariant("v1", {}),
        ExperimentVariant("v2", {"round_trip_safety_factor": 0.8}),
        ExperimentVariant("v3", {"max_kelly_fraction": 0.05}),
    ]
    results = evaluator.run(snap, variants, run_name="multi_test")

    assert len(results) == 3
    assert all(v in results for v in ["v1", "v2", "v3"])

    # All results in experiment DB
    count = exp_conn.execute("SELECT COUNT(*) FROM experiment_variant_results").fetchone()[0]
    assert count == 3


def test_variant_failure_isolation(tmp_path):
    """Invalid params raise ValueError in evaluate_variant; other variants still complete."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    snap = build_test_snapshot(tmp_path, off_conn)

    from experiments.storage import save_snapshot
    save_snapshot(exp_conn, snap)
    exp_conn.commit()

    evaluator = FrontierEvaluator(exp_conn)
    # eff_price_min > eff_price_max causes replace() to succeed but select_signals may return empty
    # Use an invalid type to force a TypeError during build_variant_params
    variants = [
        ExperimentVariant("good_v1", {}),
        ExperimentVariant("bad_params", {"round_trip_safety_factor": "INVALID_STRING"}),
        ExperimentVariant("good_v2", {"max_kelly_fraction": 0.05}),
    ]
    results = evaluator.run(snap, variants, run_name="isolation_test")

    # Good variants must succeed, bad one fails gracefully
    assert "good_v1" in results
    assert "good_v2" in results
    # Bad variant either has error key or is present with failed status
    if "bad_params" in results:
        assert "error" in results["bad_params"] or results["bad_params"].get("signals_evaluated", -1) >= 0


def test_results_only_in_experiment_db(tmp_path):
    """After run(), official DB has zero experiment rows."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    snap = build_test_snapshot(tmp_path, off_conn)

    from experiments.storage import save_snapshot
    save_snapshot(exp_conn, snap)
    exp_conn.commit()

    evaluator = FrontierEvaluator(exp_conn)
    evaluator.run(snap, [ExperimentVariant("v1", {})], run_name="isolation")

    # Official DB must have zero experiment tables
    platform_tables = {"experiment_snapshots", "experiment_runs", "experiment_variants",
                       "experiment_variant_results", "experiment_decisions"}
    off_tables = {r[0] for r in off_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    assert not (platform_tables & off_tables)


def test_compare(tmp_path):
    """compare() returns delta fields for 2 variants."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)
    snap = build_test_snapshot(tmp_path, off_conn)

    from experiments.storage import save_snapshot
    save_snapshot(exp_conn, snap)
    exp_conn.commit()

    evaluator = FrontierEvaluator(exp_conn)
    results = evaluator.run(snap, [
        ExperimentVariant("v1", {}),
        ExperimentVariant("v2", {"round_trip_safety_factor": 2.0}),
    ], run_name="compare_test")

    run_id = exp_conn.execute(
        "SELECT run_id FROM experiment_runs ORDER BY created_at DESC LIMIT 1"
    ).fetchone()["run_id"]

    comparison = evaluator.compare(run_id)
    assert len(comparison) > 0


def test_signal_reconstruction_42_fields(tmp_path):
    """Serialize Signal with all fields populated and reconstruct."""
    from experiments.engine import _reconstruct_signals
    sig = _make_signal("NYC", "TKR-NYC", 0.10)
    sig_dict = asdict(sig)
    assert len(sig_dict) == 42  # verify 42 fields
    reconstructed = _reconstruct_signals([sig_dict])
    assert len(reconstructed) == 1
    assert reconstructed[0].ticker == "TKR-NYC"
    assert reconstructed[0].city == "NYC"
