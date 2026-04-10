"""Phase 3 tests — drift circuit breaker at Step 0.

Tests verify:
1. When detect_drift returns an alert, max_kelly_fraction is halved for the cycle
2. When detect_drift returns None, params are unchanged
3. When detect_drift raises, run_cycle completes normally
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from unittest.mock import patch

import pytest

from shared.params import Params
from shared.types import ModelForecast
from state.db import init_db
from strategy_router.brain import Brain


def _db(tmp_path):
    return init_db(tmp_path / "brain.db")


def _params(**kw) -> Params:
    import dataclasses
    p = Params()
    p = dataclasses.replace(
        p,
        base_std_f=4.0,
        temp_scaling_T=1.0,
        use_empirical_ensemble=False,
        use_monte_carlo=False,
        min_executable_edge=0.05,
        min_depth_usd=0.0,
        min_open_interest=0,
        bracket_distance_min_f=0.0,
        skip_same_day_markets=False,
    )
    if kw:
        p = dataclasses.replace(p, **kw)
    return p


class TestDriftReducesParamsForCurrentCycle:
    """When detect_drift fires, max_kelly_fraction is halved and min_edge is doubled."""

    def test_drift_halves_kelly_fraction(self, tmp_path):
        conn = _db(tmp_path)
        params = _params(max_kelly_fraction=0.15, min_executable_edge=0.05)
        brain = Brain(conn, params=params, dry_run=True)

        drift_alert = {"reason": "recent_win_rate_drop", "win_rate": 0.30}

        with patch("learning.drift_detector.detect_drift_v2", side_effect=Exception("force_v1")):
            with patch("strategy_router.brain.detect_drift", return_value=drift_alert):
                brain.run_cycle(markets=[], forecasts=[])

        assert brain.params.max_kelly_fraction == pytest.approx(0.075), (
            f"Expected halved kelly=0.075, got {brain.params.max_kelly_fraction}"
        )

    def test_drift_doubles_min_edge(self, tmp_path):
        conn = _db(tmp_path)
        params = _params(max_kelly_fraction=0.15, min_executable_edge=0.05)
        brain = Brain(conn, params=params, dry_run=True)

        drift_alert = {"reason": "recent_win_rate_drop"}

        with patch("learning.drift_detector.detect_drift_v2", side_effect=Exception("force_v1")):
            with patch("strategy_router.brain.detect_drift", return_value=drift_alert):
                brain.run_cycle(markets=[], forecasts=[])

        assert brain.params.min_executable_edge == pytest.approx(0.10), (
            f"Expected doubled min_edge=0.10, got {brain.params.min_executable_edge}"
        )


class TestNoDriftParamsUnchanged:
    """When detect_drift returns None, params are unchanged."""

    def test_no_drift_kelly_unchanged(self, tmp_path):
        conn = _db(tmp_path)
        original_kelly = 0.15
        params = _params(max_kelly_fraction=original_kelly)
        brain = Brain(conn, params=params, dry_run=True)

        with patch("strategy_router.brain.detect_drift", return_value=None):
            brain.run_cycle(markets=[], forecasts=[])

        # max_kelly_fraction must still be the original value (no reduction)
        assert brain.params.max_kelly_fraction == pytest.approx(original_kelly), (
            f"Expected unchanged kelly={original_kelly}, got {brain.params.max_kelly_fraction}"
        )

    def test_no_drift_min_edge_unchanged(self, tmp_path):
        conn = _db(tmp_path)
        original_edge = 0.05
        params = _params(min_executable_edge=original_edge)
        brain = Brain(conn, params=params, dry_run=True)

        with patch("strategy_router.brain.detect_drift", return_value=None):
            brain.run_cycle(markets=[], forecasts=[])

        assert brain.params.min_executable_edge == pytest.approx(original_edge)


class TestDriftDetectorFailureDoesNotCrash:
    """When detect_drift raises, run_cycle completes normally."""

    def test_exception_does_not_crash_cycle(self, tmp_path):
        conn = _db(tmp_path)
        params = _params()
        brain = Brain(conn, params=params, dry_run=True)

        with patch("strategy_router.brain.detect_drift", side_effect=RuntimeError("DB locked")):
            result = brain.run_cycle(markets=[], forecasts=[])

        # Should return a normal summary dict (not raise)
        assert isinstance(result, dict)
        assert "cycle_at" in result

    def test_exception_leaves_original_params(self, tmp_path):
        conn = _db(tmp_path)
        original_kelly = 0.15
        params = _params(max_kelly_fraction=original_kelly)
        brain = Brain(conn, params=params, dry_run=True)

        with patch("strategy_router.brain.detect_drift", side_effect=Exception("timeout")):
            brain.run_cycle(markets=[], forecasts=[])

        # Params must be unchanged when detect_drift fails
        assert brain.params.max_kelly_fraction == pytest.approx(original_kelly)
