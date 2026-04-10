"""Tests for experiment platform foundation (Phase 1)."""
import json
import sqlite3
import pytest
import state.db
from tests.helpers.factories import make_db
from shared.params import Params
from experiments.types import (
    FrontierSnapshot,
    ExperimentVariant,
    ExperimentRun,
    build_frontier_snapshot,
    snapshot_to_dict,
    dict_to_snapshot,
    _json_default,
)
from experiments.storage import (
    get_experiment_connection,
    init_experiment_db,
    save_snapshot,
    load_snapshot,
    save_run,
    update_run_status,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_exp_db(tmp_path):
    path = tmp_path / "exp.db"
    return init_experiment_db(path), path


def _make_params():
    return Params()


def _make_signals(n=3):
    from strategies.base import Signal
    from dataclasses import asdict
    signals = []
    cities = ["NYC", "LA", "CHI", "MIA", "SEA", "DAL", "HOU", "SF"]
    for i in range(n):
        s = Signal(
            strategy_name="value_entry",
            market_id=f"mkt-{i}",
            ticker=f"TICKER-{i}",
            source="kalshi",
            city=cities[i % len(cities)],
            target_date="2026-06-01",
            market_type="above",
            high_f=75.0,
            market_price=0.45,
            fair_value=0.55,
            executable_price=0.46,
            edge=0.10,
            executable_edge=0.09,
            confidence=0.8,
            side="YES",
        )
        signals.append(asdict(s))
    return signals


def _make_snapshot(params=None, signals=None):
    params = params or _make_params()
    signals = signals or _make_signals(3)
    markets = [{"ticker": s["ticker"], "city": s["city"]} for s in signals]
    # Add extra market not in signals — should be filtered out
    markets.append({"ticker": "EXTRA-999", "city": "PHX"})
    return build_frontier_snapshot(
        cycle_number=1,
        source_env="paper",
        params=params,
        markets=markets,
        forecasts_summary=[{"city": "NYC", "target_date": "2026-06-01", "model_name": "GFS", "predicted_high_f": 75.0}],
        signals=signals,
        official_orders=[],
        allocations={"NYC": 0.5},
        open_positions=[],
        bankroll=1000.0,
        component_health={},
        degradation_multiplier=1.0,
        regime="STABLE",
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_snapshot_creation():
    snap = _make_snapshot()
    assert snap.snapshot_id and len(snap.snapshot_id) == 16
    assert snap.cycle_number == 1
    assert snap.source_env == "paper"
    assert snap.capture_scope == "core_only"
    assert len(snap.content_hash) == 64  # SHA256 hex


def test_snapshot_deterministic_hash():
    params = _make_params()
    signals = _make_signals(3)
    s1 = _make_snapshot(params, signals)
    s2 = _make_snapshot(params, signals)
    assert s1.content_hash == s2.content_hash


def test_snapshot_roundtrip():
    snap = _make_snapshot()
    d = snapshot_to_dict(snap)
    snap2 = dict_to_snapshot(d)
    assert snap2.snapshot_id == snap.snapshot_id
    assert snap2.cycle_number == snap.cycle_number
    assert snap2.source_env == snap.source_env
    assert snap2.bankroll == snap.bankroll
    assert snap2.content_hash == snap.content_hash
    assert snap2.capture_scope == snap.capture_scope
    assert snap2.signals == snap.signals


def test_params_serialization_sets():
    """Sets must survive roundtrip as sorted lists, not string representations."""
    params = Params(underperforming_cities_exclude={"SEO", "TYO"})
    snap = _make_snapshot(params=params)
    d = snapshot_to_dict(snap)
    loaded = json.loads(d["params_json"])
    exclude = loaded["underperforming_cities_exclude"]
    # Must be a list, not a string like "{'SEO', 'TYO'}"
    assert isinstance(exclude, list)
    assert set(exclude) == {"SEO", "TYO"}


def test_experiment_db_separate(tmp_path):
    """Official DB must NOT have experiment tables; experiment DB must have them."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    off_tables = {r[0] for r in off_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    exp_tables = {r[0] for r in exp_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}

    platform_tables = {"experiment_snapshots", "experiment_runs", "experiment_variants",
                       "experiment_variant_results", "experiment_decisions"}
    contamination = platform_tables & off_tables
    assert not contamination, f"Contamination: {contamination}"
    assert "experiment_snapshots" in exp_tables
    assert "experiment_decisions" in exp_tables


def test_all_tables_created(tmp_path):
    exp_conn, _ = make_exp_db(tmp_path)
    tables = {r[0] for r in exp_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    required = {
        "experiment_snapshots",
        "experiment_runs",
        "experiment_variants",
        "experiment_variant_results",
        "experiment_decisions",
    }
    assert required <= tables


def test_save_load_snapshot(tmp_path):
    conn, _ = make_exp_db(tmp_path)
    snap = _make_snapshot()
    save_snapshot(conn, snap)
    conn.commit()
    loaded = load_snapshot(conn, snap.snapshot_id)
    assert loaded is not None
    assert loaded.snapshot_id == snap.snapshot_id
    assert loaded.bankroll == snap.bankroll


def test_content_hash_dedup(tmp_path):
    """Same snapshot (same content_hash) saved twice → only 1 row."""
    conn, _ = make_exp_db(tmp_path)
    params = _make_params()
    signals = _make_signals(3)
    snap = _make_snapshot(params, signals)
    save_snapshot(conn, snap)
    conn.commit()
    # Build second snapshot with same signals/allocations/bankroll → same content_hash
    snap2 = _make_snapshot(params, signals)
    save_snapshot(conn, snap2)
    conn.commit()
    count = conn.execute("SELECT COUNT(*) FROM experiment_snapshots WHERE content_hash=?", (snap.content_hash,)).fetchone()[0]
    assert count == 1


def test_testing_mode_guard():
    """In test mode, get_experiment_connection(None) must raise."""
    assert state.db._TESTING_MODE is True  # conftest sets this
    with pytest.raises(RuntimeError, match="production experiment database"):
        get_experiment_connection(None)


def test_trust_level_check_constraint(tmp_path):
    """Inserting a run with trust_level != 'research' must fail."""
    conn, _ = make_exp_db(tmp_path)
    import uuid
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO experiment_runs (run_id, snapshot_id, name, trust_level, created_at) "
            "VALUES (?,?,?,?,?)",
            (uuid.uuid4().hex[:16], "snap1", "test", "production", "2026-01-01"),
        )
        conn.commit()


def test_markets_filtered_to_signal_tickers():
    """build_frontier_snapshot must filter markets to only signal tickers."""
    signals = _make_signals(3)
    sig_tickers = {s["ticker"] for s in signals}
    extra_markets = [{"ticker": s["ticker"], "city": s["city"]} for s in signals]
    extra_markets += [{"ticker": f"NOISE-{i}", "city": "PHX"} for i in range(10)]

    snap = build_frontier_snapshot(
        cycle_number=1,
        source_env="paper",
        params=_make_params(),
        markets=extra_markets,
        forecasts_summary=[],
        signals=signals,
        official_orders=[],
        allocations={},
        open_positions=[],
        bankroll=1000.0,
        component_health={},
        degradation_multiplier=1.0,
        regime="STABLE",
    )
    stored_markets = json.loads(snap.markets_json)
    stored_tickers = {m["ticker"] for m in stored_markets}
    assert stored_tickers == sig_tickers
    assert len(stored_markets) == 3


def test_json_default_set():
    result = json.dumps({"x": {3, 1, 2}}, default=_json_default)
    assert json.loads(result) == {"x": [1, 2, 3]}


def test_json_default_tuple():
    result = json.dumps({"x": (0.7, 1.8)}, default=_json_default)
    assert json.loads(result) == {"x": [0.7, 1.8]}
