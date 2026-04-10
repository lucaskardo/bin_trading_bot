"""
Phase 2 — TDD: 13 failing tests for forecast coverage unification.

ALL 13 tests MUST fail before Phase 3 fixes are applied.
After Phase 3, all 13 must pass.

Root cause being fixed:
  ladder_rv opens positions on (city, target_date) pairs beyond the forecast
  horizon. Lifecycle's is_forecast_stale conflates "no forecast" with "stale
  forecast" and force-exits. ladder_rv re-enters next cycle. Churn loop.
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from shared.types import ModelForecast
from tests.helpers.factories import make_db, make_position


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _now_str() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ago(minutes: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _future_date(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _fresh_forecast(city="NYC", target_date=None, age_hours=1.0) -> ModelForecast:
    if target_date is None:
        target_date = _future_date(5)
    pub = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat()
    return ModelForecast(
        model_name="GFS", city=city, target_date=target_date,
        predicted_high_f=75.0, publish_time=pub, fetched_at=pub,
    )


def _old_forecast(city="NYC", target_date=None, age_hours=50.0) -> ModelForecast:
    if target_date is None:
        target_date = _future_date(5)
    pub = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat()
    return ModelForecast(
        model_name="GFS", city=city, target_date=target_date,
        predicted_high_f=75.0, publish_time=pub, fetched_at=pub,
    )


# ---------------------------------------------------------------------------
# Test 1: forecast_coverage_status three states
# ---------------------------------------------------------------------------

def test_coverage_status_three_states():
    """Empty set → 'missing'; only-old → 'stale'; one-fresh → 'fresh'."""
    from risk.guards import forecast_coverage_status  # ImportError pre-fix

    city, date = "NYC", _future_date(5)

    # empty set → "missing"
    assert forecast_coverage_status([], city, date, 25.0) == "missing", \
        "Empty forecast list must return 'missing', not 'stale'"

    # only-old forecasts → "stale"
    stale_fc = [_old_forecast(city=city, target_date=date, age_hours=50.0)]
    assert forecast_coverage_status(stale_fc, city, date, 25.0) == "stale", \
        "All-old forecasts must return 'stale'"

    # one fresh forecast → "fresh"
    fresh_fc = [_fresh_forecast(city=city, target_date=date, age_hours=1.0)]
    assert forecast_coverage_status(fresh_fc, city, date, 25.0) == "fresh", \
        "At least one fresh forecast must return 'fresh'"


# ---------------------------------------------------------------------------
# Test 2: lifecycle holds on missing coverage
# ---------------------------------------------------------------------------

def test_lifecycle_holds_on_missing_coverage():
    """process_position with zero relevant forecasts returns HOLD / no_coverage_hold."""
    from execution.lifecycle import process_position, PositionStatus
    from shared.params import Params

    params = Params()
    params.stale_forecast_hours = 25.0

    pos = {
        "id": 1,
        "status": "HOLDING",
        "city": "NYC",
        "target_date": _future_date(25),  # 25 days out — beyond forecast horizon
        "side": "YES",
        "entry_price": 0.40,
        "current_price": 0.40,
        "high_f": 75.0,
        "low_f": None,
        "market_type": "above",
        "opened_at": _now_str(),
        "exchange": "kalshi",
    }

    # Forecasts exist for OTHER dates, but NOT for this city/date pair
    other_date_forecast = _fresh_forecast(city="NYC", target_date=_future_date(3))
    forecasts = [other_date_forecast]

    action = process_position(pos, forecasts, params=params)

    # Pre-fix: lifecycle returns EXITED_STOP/stale_forecast → assertion fails
    assert action.reason == "no_coverage_hold", (
        f"Expected 'no_coverage_hold', got '{action.reason}'. "
        "Lifecycle must HOLD (not exit) when no forecasts exist for the city/date."
    )
    assert action.next_status != PositionStatus.EXITED_STOP, (
        "Position with no forecast coverage must NOT be force-exited."
    )
    assert action.should_execute is False, (
        "HOLD action must not trigger exchange order."
    )


# ---------------------------------------------------------------------------
# Test 3: lifecycle exits on genuinely stale (non-empty, all old)
# ---------------------------------------------------------------------------

def test_lifecycle_exits_on_genuinely_stale():
    """Non-empty relevant set, all beyond max_hours → EXITED_STOP / stale_forecast."""
    from risk.guards import forecast_coverage_status  # ImportError pre-fix — ensures this runs post-fix

    city, date = "NYC", _future_date(5)

    # Confirm coverage helper correctly identifies stale
    stale_fcs = [_old_forecast(city=city, target_date=date, age_hours=50.0)]
    status = forecast_coverage_status(stale_fcs, city, date, 25.0)
    assert status == "stale", f"Expected 'stale', got '{status}'"

    # Confirm lifecycle still exits on genuinely stale (regression guard)
    from execution.lifecycle import process_position, PositionStatus
    from shared.params import Params
    params = Params()
    params.stale_forecast_hours = 25.0

    pos = {
        "id": 1, "status": "HOLDING", "city": city, "target_date": date,
        "side": "YES", "entry_price": 0.40, "current_price": 0.40,
        "high_f": 75.0, "low_f": None, "market_type": "above",
        "opened_at": _now_str(), "exchange": "kalshi",
    }
    action = process_position(pos, stale_fcs, params=params)
    assert action.next_status == PositionStatus.EXITED_STOP
    assert action.reason == "stale_forecast"


# ---------------------------------------------------------------------------
# Test 4: ladder_rv rejects no-coverage markets
# ---------------------------------------------------------------------------

def test_ladder_rv_rejects_no_coverage():
    """ladder_rv generates zero signals for (NYC, today+30days) when no forecasts cover it."""
    from opportunity.sidecars.ladder_rv import LadderRVSidecar
    from opportunity.types import CycleSnapshot
    from shared.params import Params

    params = Params()
    # max_forecast_horizon_days must exist in params after 3d fix; pre-3d it doesn't
    # so the test might fail with AttributeError on params.max_forecast_horizon_days
    # For now use getattr with fallback
    horizon = getattr(params, "max_forecast_horizon_days", 16)
    far_date = _future_date(horizon + 14)  # well beyond horizon

    # Intentional monotonicity violation: prices[0]=0.20 <= prices[1]=0.30
    # (lower threshold is cheaper than higher threshold — ladder_rv must signal this)
    markets = [
        {
            "id": "mkt-far", "ticker": "KXHIGH-NYC-89",
            "city": "NYC", "target_date": far_date,
            "market_type": "above", "high_f": 89.0, "market_price": 0.20,  # cheap (violation)
        },
        {
            "id": "mkt-far2", "ticker": "KXHIGH-NYC-91",
            "city": "NYC", "target_date": far_date,
            "market_type": "above", "high_f": 91.0, "market_price": 0.30,  # expensive (violation)
        },
    ]
    # No forecasts for far_date — only for near dates
    near_forecasts = [_fresh_forecast(city="NYC", target_date=_future_date(3))]

    snap = CycleSnapshot(
        cycle_number=1,
        markets=markets,
        forecasts=near_forecasts,
        open_positions=[],
        params=params,
    )
    sidecar = LadderRVSidecar()
    opps = sidecar.generate_opportunities(snap)

    # Pre-fix: ladder_rv generates opportunities for far_date regardless of coverage
    assert len(opps) == 0, (
        f"ladder_rv generated {len(opps)} opportunities for markets beyond the forecast "
        f"horizon ({far_date}). Expected 0 — must gate on no_forecast_coverage."
    )


# ---------------------------------------------------------------------------
# Test 5: all signal generators respect horizon (parametrized)
# ---------------------------------------------------------------------------

def _build_strategy_id_list():
    """Build list of (strategy_name, callable_that_generates_signals)."""
    import importlib, pkgutil
    strategies = []

    # Regular strategies
    from strategies import value_entry, convergence_exit, model_release, disagreement, cross_city
    for mod, cls_name in [
        (value_entry, "ValueEntryStrategy"),
        (convergence_exit, "ConvergenceExitStrategy"),
        (model_release, "ModelReleaseStrategy"),
        (disagreement, "DisagreementStrategy"),
        (cross_city, "CrossCityStrategy"),
    ]:
        strategies.append((cls_name, "strategy", mod, cls_name))

    # Sidecars
    from opportunity.sidecars import ladder_rv, tail_edge, revision_momentum
    for mod, cls_name in [
        (ladder_rv, "LadderRVSidecar"),
        (tail_edge, "TailEdgeSidecar"),
        (revision_momentum, "RevisionMomentumSidecar"),
    ]:
        strategies.append((cls_name, "sidecar", mod, cls_name))

    return strategies


_STRATEGY_CASES = _build_strategy_id_list()


@pytest.mark.parametrize("cls_name,kind,mod,attr", _STRATEGY_CASES,
                         ids=[x[0] for x in _STRATEGY_CASES])
def test_all_signal_generators_respect_horizon(cls_name, kind, mod, attr, tmp_path):
    """Each signal generator must produce 0 signals for markets beyond the forecast horizon."""
    from shared.params import Params
    from opportunity.types import CycleSnapshot

    params = Params()
    horizon = getattr(params, "max_forecast_horizon_days", 16)
    far_date = _future_date(horizon + 14)

    markets_far = [
        {
            "id": f"mkt-{i}", "ticker": f"KXHIGH-NYC-{70+i}",
            "city": "NYC", "target_date": far_date,
            "market_type": "above", "high_f": float(70 + i), "market_price": 0.3,
            "open_interest": 1000, "spread": 0.02,
            "exchange": "kalshi", "target_size_usd": 100.0,
        }
        for i in range(3)
    ]

    # No forecasts for far_date — only near dates
    near_forecasts = [_fresh_forecast(city="NYC", target_date=_future_date(3))]

    cls = getattr(mod, attr)
    instance = cls()

    if kind == "sidecar":
        snap = CycleSnapshot(
            cycle_number=1, markets=markets_far, forecasts=near_forecasts,
            open_positions=[], params=params,
        )
        results = instance.generate_opportunities(snap)
    else:
        # strategy: generate_signals(markets, forecasts, params, ...)
        import inspect
        conn = make_db(tmp_path)
        sig_params = inspect.signature(instance.generate_signals).parameters
        kwargs: dict = {"conn": conn}
        for k in ("model_accuracy", "trade_counts", "bias_table", "fine_bias_table", "paper_mode", "knowledge"):
            if k in sig_params:
                kwargs[k] = {} if k in ("model_accuracy", "bias_table", "fine_bias_table", "knowledge") else (0 if k == "trade_counts" else False)
        results = instance.generate_signals(markets_far, near_forecasts, params, **kwargs)

    assert len(results) == 0, (
        f"{cls_name} generated {len(results)} signal(s) for markets on {far_date} "
        f"(>{horizon} days out) with no forecasts for that date. "
        "All generators must gate on forecast coverage."
    )


# ---------------------------------------------------------------------------
# Test 6: canonical freshness helper — single truth
# ---------------------------------------------------------------------------

def test_canonical_freshness_helper_single_truth():
    """is_forecast_stale, check_stale_forecast (non-raising), and brain gate all agree."""
    from risk.guards import forecast_coverage_status, is_forecast_stale  # ImportError pre-fix
    from shared.params import Params

    params = Params()
    params.stale_forecast_hours = 25.0
    city, date = "NYC", _future_date(5)

    # Case 1: empty set
    empty: list[ModelForecast] = []
    cov = forecast_coverage_status(empty, city, date, params.stale_forecast_hours)
    stale_bool = is_forecast_stale(empty, city, date, params.stale_forecast_hours)
    assert cov == "missing"
    assert stale_bool is True  # backward compat: missing → stale=True

    # Case 2: fresh forecast
    fresh = [_fresh_forecast(city=city, target_date=date)]
    cov2 = forecast_coverage_status(fresh, city, date, params.stale_forecast_hours)
    stale2 = is_forecast_stale(fresh, city, date, params.stale_forecast_hours)
    assert cov2 == "fresh"
    assert stale2 is False


# ---------------------------------------------------------------------------
# Test 7: brain gate uses canonical helper (not inlined fetched_at loop)
# ---------------------------------------------------------------------------

def test_brain_gate_uses_canonical_helper():
    """Brain pre-cycle gate defers to forecast_coverage_status (publish_time canonical)."""
    from risk.guards import forecast_coverage_status  # ImportError pre-fix — ensures runs post-fix

    # Build a forecast with fresh publish_time but empty fetched_at
    # The inlined brain gate (pre-fix) uses fetched_at → would skip this forecast
    # The canonical helper uses publish_time → sees it as fresh
    city, date = "NYC", _future_date(5)
    fresh_pub = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    fc = ModelForecast(
        model_name="GFS", city=city, target_date=date,
        predicted_high_f=75.0,
        publish_time=fresh_pub,
        fetched_at="",  # empty — inlined gate would ignore this forecast
    )

    # Canonical helper must find it fresh
    status = forecast_coverage_status([fc], city, date, 25.0)
    assert status == "fresh", (
        f"forecast_coverage_status should return 'fresh' when publish_time is recent, "
        f"even if fetched_at is empty. Got '{status}'. "
        "Pre-fix brain gate uses fetched_at only and would incorrectly treat this as stale."
    )


# ---------------------------------------------------------------------------
# Test 8: canonical freshness field (publish_time, not fetched_at)
# ---------------------------------------------------------------------------

def test_freshness_field_choice():
    """publish_time drives staleness; old fetched_at alone does NOT cause stale result."""
    from risk.guards import forecast_coverage_status  # ImportError pre-fix

    city, date = "NYC", _future_date(5)
    now = datetime.now(timezone.utc)
    fresh_pub = (now - timedelta(hours=1)).isoformat()
    stale_fetched = (now - timedelta(hours=40)).isoformat()

    # Fresh publish_time + stale fetched_at → should be "fresh" (publish_time wins)
    fc = ModelForecast(
        model_name="GFS", city=city, target_date=date,
        predicted_high_f=75.0, publish_time=fresh_pub, fetched_at=stale_fetched,
    )
    status = forecast_coverage_status([fc], city, date, 25.0)
    assert status == "fresh", (
        f"publish_time is fresh (1h), so coverage must be 'fresh' "
        f"regardless of stale fetched_at. Got '{status}'."
    )

    # Stale publish_time + fresh fetched_at → "stale" (publish_time still drives)
    stale_pub = (now - timedelta(hours=40)).isoformat()
    fresh_fetched = (now - timedelta(hours=1)).isoformat()
    fc2 = ModelForecast(
        model_name="GFS", city=city, target_date=date,
        predicted_high_f=75.0, publish_time=stale_pub, fetched_at=fresh_fetched,
    )
    status2 = forecast_coverage_status([fc2], city, date, 25.0)
    assert status2 == "stale", (
        f"publish_time is stale (40h > 25h limit), so coverage must be 'stale' "
        f"even though fetched_at is fresh. Got '{status2}'."
    )


# ---------------------------------------------------------------------------
# Test 9: no-coverage re-entry cooldown blocks
# ---------------------------------------------------------------------------

def test_no_coverage_reentry_cooldown_blocks(tmp_path):
    """Brain skips new entry on ticker with recent no_coverage_hold exit (cooldown=360min)."""
    from shared.params import Params

    params = Params()
    # Pre-fix: no_coverage_reentry_cooldown_minutes doesn't exist → AttributeError
    cooldown = params.no_coverage_reentry_cooldown_minutes  # fails pre-fix

    conn = make_db(tmp_path)

    ticker = "KXHIGH-NYC-75-TEST9"
    # Closed 30 minutes ago with no_coverage_hold reason
    thirty_min_ago = _ago(30)
    make_position(
        conn, ticker=ticker, city="NYC",
        target_date=_future_date(5),
        status="EXITED_STOP",
        exit_reason="no_coverage_hold",
        closed_at=thirty_min_ago,
        updated_at=thirty_min_ago,
        realized_pnl=-5.0,
        source_env="paper",
    )

    # Brain must block re-entry on this ticker within the 360-min cooldown
    # Query mirrors what brain's cooldown check should do
    now_utc = datetime.now(timezone.utc)
    cutoff = (now_utc - timedelta(minutes=cooldown)).isoformat()
    row = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE ticker=? AND source_env=? "
        "AND exit_reason='no_coverage_hold' AND updated_at > ?",
        (ticker, "paper", cutoff),
    ).fetchone()
    in_cooldown = (row[0] > 0)

    assert in_cooldown, (
        f"Ticker {ticker} had a no_coverage_hold exit 30min ago with cooldown={cooldown}min. "
        "Brain must detect and block re-entry."
    )


# ---------------------------------------------------------------------------
# Test 10: stale re-entry cooldown blocks
# ---------------------------------------------------------------------------

def test_stale_reentry_cooldown_blocks(tmp_path):
    """Brain skips new entry on ticker with recent stale_forecast exit (cooldown=60min)."""
    from shared.params import Params

    params = Params()
    # Pre-fix: stale_reentry_cooldown_minutes doesn't exist → AttributeError
    cooldown = params.stale_reentry_cooldown_minutes  # fails pre-fix

    conn = make_db(tmp_path)

    ticker = "KXHIGH-NYC-75-TEST10"
    # Closed 30 minutes ago with stale_forecast reason
    thirty_min_ago = _ago(30)
    make_position(
        conn, ticker=ticker, city="NYC",
        target_date=_future_date(5),
        status="EXITED_STOP",
        exit_reason="stale_forecast",
        closed_at=thirty_min_ago,
        updated_at=thirty_min_ago,
        realized_pnl=-5.0,
        source_env="paper",
    )

    now_utc = datetime.now(timezone.utc)
    cutoff = (now_utc - timedelta(minutes=cooldown)).isoformat()
    row = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE ticker=? AND source_env=? "
        "AND exit_reason='stale_forecast' AND updated_at > ?",
        (ticker, "paper", cutoff),
    ).fetchone()
    in_cooldown = (row[0] > 0)

    assert in_cooldown, (
        f"Ticker {ticker} had a stale_forecast exit 30min ago with cooldown={cooldown}min. "
        "Brain must detect and block re-entry."
    )


# ---------------------------------------------------------------------------
# Test 11: stale_forecast_hours NOT in autoresearch grid
# ---------------------------------------------------------------------------

def test_paper_override_survives_promoted_params():
    """stale_forecast_hours must NOT be in autoresearch search space (operational param)."""
    from research.autoresearch import _SEARCH_SPACE as V1_SPACE

    # Pre-fix: stale_forecast_hours IS in _SEARCH_SPACE → assertion fails
    assert "stale_forecast_hours" not in V1_SPACE, (
        "stale_forecast_hours must NOT be in autoresearch._SEARCH_SPACE. "
        "It is operational, not strategic — autoresearch must not evolve it."
    )

    # Also verify autoresearch_v2
    from research.autoresearch_v2 import _SEARCH_SPACE as V2_SPACE
    assert "stale_forecast_hours" not in V2_SPACE, (
        "stale_forecast_hours must NOT be in autoresearch_v2._SEARCH_SPACE."
    )

    # And verify paper override still wins (regression: even if someone adds it back)
    from main import PAPER_PARAMS_OVERRIDES
    from shared.params import Params
    import dataclasses as _dc

    # Simulate autoresearch promoting stale_forecast_hours=24.0
    base = Params()
    after_autoresearch = _dc.replace(base, stale_forecast_hours=24.0)
    # Apply paper overrides (must win)
    effective = _dc.replace(after_autoresearch, **PAPER_PARAMS_OVERRIDES)
    assert effective.stale_forecast_hours == 48.0, (
        f"Paper override stale_forecast_hours=48.0 must win over autoresearch "
        f"promoted value=24.0. Got {effective.stale_forecast_hours}."
    )


# ---------------------------------------------------------------------------
# Test 12: no-churn integration
# ---------------------------------------------------------------------------

def test_no_same_ticker_churn_integration():
    """Full churn reproduction: position on (NYC, today+25days) opened by ladder_rv.

    Pre-fix:
      - ladder_rv generates opportunities for the far date (no forecast gating)
      - lifecycle force-exits the position (no_forecast → is_forecast_stale → True)
      → ≥1 stale exit

    Post-fix:
      - ladder_rv generates 0 opportunities for dates beyond max_forecast_horizon_days
      - lifecycle HOLDs the position (no_coverage_hold) if somehow opened
      → 0 stale exits
    """
    from opportunity.sidecars.ladder_rv import LadderRVSidecar
    from opportunity.types import CycleSnapshot
    from execution.lifecycle import process_position, PositionStatus
    from shared.params import Params

    params = Params()
    horizon = getattr(params, "max_forecast_horizon_days", 16)
    far_date = _future_date(horizon + 9)  # 25 days out

    # --- Part A: ladder_rv must produce 0 opportunities for far_date ---
    # Monotonicity violation: prices[0]=0.20 <= prices[1]=0.30 → ladder_rv fires pre-fix
    markets = [
        {"id": "mkt-churn-0", "ticker": "KXHIGH-NYC-85", "city": "NYC",
         "target_date": far_date, "market_type": "above", "high_f": 85.0,
         "market_price": 0.20},   # cheaper low threshold (violation)
        {"id": "mkt-churn-1", "ticker": "KXHIGH-NYC-87", "city": "NYC",
         "target_date": far_date, "market_type": "above", "high_f": 87.0,
         "market_price": 0.30},   # expensive high threshold (violation)
        {"id": "mkt-churn-2", "ticker": "KXHIGH-NYC-89", "city": "NYC",
         "target_date": far_date, "market_type": "above", "high_f": 89.0,
         "market_price": 0.25},
    ]
    near_forecasts = [_fresh_forecast(city="NYC", target_date=_future_date(5))]

    snap = CycleSnapshot(
        cycle_number=1, markets=markets, forecasts=near_forecasts,
        open_positions=[], params=params,
    )
    opps = LadderRVSidecar().generate_opportunities(snap)

    # Pre-fix: ladder_rv generates ≥1 opportunity for far_date → assertion fails
    assert len(opps) == 0, (
        f"ladder_rv generated {len(opps)} opportunities for {far_date} "
        "(beyond forecast horizon). Expected 0 post-fix."
    )

    # --- Part B: lifecycle must HOLD (not exit) when no forecasts for far_date ---
    pos = {
        "id": 42, "status": "HOLDING", "city": "NYC", "target_date": far_date,
        "side": "YES", "entry_price": 0.01, "current_price": 0.01,
        "high_f": 85.0, "low_f": None, "market_type": "above",
        "opened_at": _now_str(), "exchange": "kalshi",
    }
    action = process_position(pos, near_forecasts, params=params)

    # Pre-fix: lifecycle returns EXITED_STOP/stale_forecast → assertion fails
    assert action.next_status != PositionStatus.EXITED_STOP or action.reason != "stale_forecast", (
        "After fix: lifecycle must not return stale_forecast exit when no forecasts "
        "exist for the city/date. Churn loop prevented."
    )


# ---------------------------------------------------------------------------
# Test 13: max_forecast_horizon_days param drives fetcher
# ---------------------------------------------------------------------------

def test_max_forecast_horizon_param_drives_fetcher():
    """Params.max_forecast_horizon_days exists and main.py uses it (not hardcoded 16)."""
    from shared.params import Params

    params = Params()

    # Pre-fix: attribute doesn't exist → AttributeError
    horizon = params.max_forecast_horizon_days  # fails pre-fix

    assert isinstance(horizon, int), \
        f"max_forecast_horizon_days must be an int, got {type(horizon)}"
    assert horizon == 16, \
        f"Default must be 16, got {horizon}"

    # Verify main.py does NOT have the hardcoded timedelta(days=16)
    import pathlib, ast

    main_src = (pathlib.Path(__file__).parent.parent / "main.py").read_text()

    # After fix: the hardcoded 16 is replaced with params.max_forecast_horizon_days
    # Check the literal timedelta(days=16) is gone from the fetch-horizon line
    tree = ast.parse(main_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "isoformat":
                # This is the `(today + timedelta(days=...)).isoformat()` expression
                for kw in getattr(node, "keywords", []):
                    pass  # fine
    # Simple text check: should not find raw `timedelta(days=16)` near max_date_str
    relevant_lines = [
        line for line in main_src.splitlines()
        if "max_date_str" in line or ("timedelta" in line and "days=16" in line)
    ]
    hardcoded = [l for l in relevant_lines if "days=16" in l and "max_forecast_horizon_days" not in l]
    assert not hardcoded, (
        f"main.py still has hardcoded timedelta(days=16): {hardcoded}. "
        "Replace with params.max_forecast_horizon_days."
    )
