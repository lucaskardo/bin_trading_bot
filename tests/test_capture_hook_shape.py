"""
Phase 1 — Snapshot shape validation tests.

Verifies that:
1. build_frontier_snapshot() (the core of brain.py:881) produces snapshots whose
   shape is consumable by FrontierEvaluator.evaluate_variant.
2. When _regime is None (regime detection failed), the capture hook still produces
   a valid snapshot with regime='unknown'.

These tests exercise the same code path the brain's capture hook calls, without
needing a full Brain.run_cycle() invocation (which requires extensive mocking of
exchange connections and DB state).
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timezone, timedelta

import pytest

from experiments.types import (
    build_frontier_snapshot,
    ExperimentVariant,
    dict_to_snapshot,
    snapshot_to_dict,
)
from experiments.storage import init_experiment_db, save_snapshot, load_snapshot
from experiments.engine import FrontierEvaluator, _reconstruct_signals
from strategies.base import Signal
from shared.params import Params


# ── helpers ──────────────────────────────────────────────────────────────────

def _future_date(days: int = 5) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _make_params() -> Params:
    p = Params()
    p.min_executable_edge = 0.05
    p.min_depth_usd = 0.0
    p.min_open_interest = 0
    p.bracket_distance_min_f = 0.0
    p.skip_same_day_markets = False
    p.use_monte_carlo = False
    p.use_empirical_ensemble = False
    return p


def _make_signal(ticker: str = "KXHIGH-NYC-75", city: str = "NYC",
                 target_date: str | None = None) -> Signal:
    td = target_date or _future_date()
    return Signal(
        strategy_name="value_entry",
        market_id="mkt1",
        ticker=ticker,
        source="kalshi",
        city=city,
        target_date=td,
        market_type="above",
        high_f=75.0,
        market_price=0.30,
        fair_value=0.52,
        executable_price=0.32,
        edge=0.22,
        executable_edge=0.18,
        effective_prob=0.52,
        effective_price=0.32,
        effective_edge=0.20,
        confidence=0.80,
        consensus_f=78.0,
        agreement=1.5,
        n_models=3,
        side="YES",
        execution_depth_usd=300.0,
    )


def _make_market(ticker: str = "KXHIGH-NYC-75", city: str = "NYC",
                 target_date: str | None = None) -> dict:
    td = target_date or _future_date()
    return {
        "id": "mkt1",
        "ticker": ticker,
        "city": city,
        "target_date": td,
        "market_type": "above",
        "high_f": 75.0,
        "market_price": 0.30,
        "open_interest": 500,
        "exchange": "kalshi",
    }


def _make_forecast_summary(city: str = "NYC", target_date: str | None = None) -> dict:
    td = target_date or _future_date()
    return {
        "city": city,
        "target_date": td,
        "model_name": "GFS",
        "predicted_high_f": 78.0,
    }


def _make_order(signal: Signal, accepted: bool = True) -> dict:
    return {
        "signal": dataclasses.asdict(signal),
        "size_usd": 50.0 if accepted else 0.0,
        "reason_skipped": None if accepted else "min_executable_edge",
        "signal_uid": "test-uid-001",
    }


# ── tests ─────────────────────────────────────────────────────────────────────

class TestCaptureHookProducesValidSnapshot:
    """
    Verify that build_frontier_snapshot (called by brain.py:881) produces a
    snapshot that can round-trip through storage and be consumed by the engine.
    """

    def test_capture_hook_produces_valid_snapshot(self, tmp_path):
        """
        End-to-end shape test:
        1. Build snapshot via build_frontier_snapshot (core of capture hook)
        2. Save to temp experiment DB
        3. Load back and verify all fields populated
        4. Verify Signal reconstruction round-trips losslessly
        5. Verify evaluate_variant runs without exceptions
        """
        exp_path = tmp_path / "exp.db"
        exp_conn = init_experiment_db(exp_path)

        params = _make_params()
        sig = _make_signal()
        market = _make_market()
        forecast_summary = _make_forecast_summary()
        order = _make_order(sig, accepted=True)

        # --- Build snapshot (same call as brain.py:881) ---
        snap = build_frontier_snapshot(
            cycle_number=42,
            source_env="paper",
            params=params,
            markets=[market],
            forecasts_summary=[forecast_summary],
            signals=[dataclasses.asdict(sig)],
            official_orders=[order],
            allocations={"value_entry": 500.0},
            open_positions=[],
            bankroll=5000.0,
            component_health={"forecaster": 1.0, "executor": 0.9},
            degradation_multiplier=1.0,
            regime="STABLE",
        )

        # --- Save and reload ---
        save_snapshot(exp_conn, snap)
        exp_conn.commit()
        loaded = load_snapshot(exp_conn, snap.snapshot_id)

        # --- Field population checks ---
        assert loaded is not None, "snapshot not found after save"
        assert loaded.snapshot_id == snap.snapshot_id
        assert loaded.cycle_number == 42
        assert loaded.source_env == "paper"
        assert loaded.bankroll == 5000.0
        assert loaded.regime == "STABLE"
        assert loaded.capture_scope == "core_only"
        assert loaded.content_hash, "content_hash should be non-empty"
        assert loaded.created_at, "created_at should be non-empty"
        assert loaded.params_snapshot, "params_snapshot should be populated"

        # --- Signal round-trip check ---
        reconstructed = _reconstruct_signals(loaded.signals)
        assert len(reconstructed) == 1
        orig_fields = dataclasses.asdict(sig)
        rt_fields = dataclasses.asdict(reconstructed[0])
        signal_dc_fields = set(Signal.__dataclass_fields__)
        for field_name in signal_dc_fields:
            orig_val = orig_fields.get(field_name)
            rt_val = rt_fields.get(field_name)
            assert orig_val == rt_val, (
                f"Signal field '{field_name}' changed after round-trip: "
                f"{orig_val!r} → {rt_val!r}"
            )

        # --- evaluate_variant round-trip ---
        variant = ExperimentVariant(name="baseline", params_overrides={})
        evaluator = FrontierEvaluator(experiment_conn=exp_conn)
        result = evaluator.evaluate_variant(loaded, variant)
        assert "signals_evaluated" in result
        assert "decisions" in result
        assert isinstance(result["decisions"], list)

    def test_snapshot_to_dict_round_trips_cleanly(self, tmp_path):
        """snapshot_to_dict / dict_to_snapshot are inverse operations."""
        params = _make_params()
        sig = _make_signal()

        snap = build_frontier_snapshot(
            cycle_number=1,
            source_env="paper",
            params=params,
            markets=[_make_market()],
            forecasts_summary=[_make_forecast_summary()],
            signals=[dataclasses.asdict(sig)],
            official_orders=[_make_order(sig)],
            allocations={"value_entry": 200.0},
            open_positions=[],
            bankroll=1000.0,
            component_health={},
            degradation_multiplier=1.0,
            regime="TRANSITIONAL",
        )

        d = snapshot_to_dict(snap)
        restored = dict_to_snapshot(d)

        assert restored.snapshot_id == snap.snapshot_id
        assert restored.regime == "TRANSITIONAL"
        assert restored.bankroll == snap.bankroll
        assert restored.signals == snap.signals
        assert restored.allocations == snap.allocations
        # params_snapshot round-trips through JSON: sets→lists, tuples→lists.
        # Verify all scalar params are preserved; container types are serialization artefacts.
        import dataclasses as _dc
        for f in _dc.fields(Params()):
            if f.name in ("underperforming_cities_exclude", "temp_scaling_range",
                          "clusters", "data_driven_model_exclusions"):
                continue  # container types that change representation through JSON
            assert restored.params_snapshot.get(f.name) == snap.params_snapshot.get(f.name), (
                f"params_snapshot[{f.name!r}] changed after round-trip"
            )

    def test_params_snapshot_keys_match_current_params(self, tmp_path):
        """Params snapshot must not contain keys absent from current Params class."""
        params = _make_params()
        current_fields = {f.name for f in dataclasses.fields(Params())}

        snap = build_frontier_snapshot(
            cycle_number=99,
            source_env="paper",
            params=params,
            markets=[],
            forecasts_summary=[],
            signals=[],
            official_orders=[],
            allocations={},
            open_positions=[],
            bankroll=500.0,
            component_health={},
            degradation_multiplier=1.0,
            regime="STABLE",
        )

        snap_param_keys = set(snap.params_snapshot.keys())
        extra = snap_param_keys - current_fields
        assert not extra, (
            f"params_snapshot contains keys not in current Params: {sorted(extra)}"
        )


class TestCaptureHookHandlesMissingRegime:
    """
    Verify that when _regime is None (regime detection failed), the capture
    hook logic still produces a valid snapshot with regime='unknown'.
    """

    def test_capture_hook_handles_missing_regime(self, tmp_path):
        """
        Simulate the brain hook's regime fallback:
          _regime_val = locals().get('_regime')  # → None
          _regime_str = _regime_val.value if hasattr(_regime_val, 'value') else 'unknown'
        The resulting snapshot must have regime='unknown' and pass evaluate_variant.
        """
        exp_path = tmp_path / "exp.db"
        exp_conn = init_experiment_db(exp_path)
        params = _make_params()

        # Simulate _regime = None → regime_str = 'unknown'
        _regime_val = None
        regime_str = _regime_val.value if hasattr(_regime_val, 'value') else 'unknown'
        assert regime_str == "unknown"

        snap = build_frontier_snapshot(
            cycle_number=10,
            source_env="paper",
            params=params,
            markets=[],
            forecasts_summary=[],
            signals=[],
            official_orders=[],
            allocations={},
            open_positions=[],
            bankroll=2000.0,
            component_health={},
            degradation_multiplier=1.0,
            regime=regime_str,
        )

        assert snap.regime == "unknown"

        # Save and verify it loads + engine can consume it
        save_snapshot(exp_conn, snap)
        exp_conn.commit()
        loaded = load_snapshot(exp_conn, snap.snapshot_id)
        assert loaded is not None
        assert loaded.regime == "unknown"

        variant = ExperimentVariant(name="baseline", params_overrides={})
        evaluator = FrontierEvaluator(experiment_conn=exp_conn)
        result = evaluator.evaluate_variant(loaded, variant)
        assert result["signals_evaluated"] == 0
        assert result["decisions"] == []

    def test_known_regime_values_are_valid(self, tmp_path):
        """Each known Regime enum value produces a valid snapshot."""
        exp_path = tmp_path / "exp.db"
        exp_conn = init_experiment_db(exp_path)
        params = _make_params()

        from learning.regime_detector import Regime
        for i, regime in enumerate(Regime):
            # Use different bankrolls to ensure unique content_hash per snapshot
            snap = build_frontier_snapshot(
                cycle_number=i + 1,
                source_env="paper",
                params=params,
                markets=[],
                forecasts_summary=[],
                signals=[],
                official_orders=[],
                allocations={},
                open_positions=[],
                bankroll=1000.0 + i * 100,
                component_health={},
                degradation_multiplier=1.0,
                regime=regime.value,
            )
            assert snap.regime == regime.value
            save_snapshot(exp_conn, snap)
            exp_conn.commit()
            loaded = load_snapshot(exp_conn, snap.snapshot_id)
            assert loaded is not None
            assert loaded.regime == regime.value
