"""Phase 1 tests — data-driven model exclusions via Params.

Tests verify:
1. data_driven_model_exclusions filters models from compute_fair_value
2. Hardcoded exclusions still fire when data_driven field is empty
3. Data-driven overrides hardcoded for that city
4. All-excluded city returns (None, ...) from compute_fair_value
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timezone, timedelta

import pytest

from core.forecaster import compute_fair_value
from shared.params import Params
from shared.types import ModelForecast


def _future_date(days: int = 5) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _forecast(
    city: str,
    target_date: str,
    model_name: str,
    predicted_high_f: float = 75.0,
) -> ModelForecast:
    return ModelForecast(
        model_name=model_name,
        city=city,
        target_date=target_date,
        predicted_high_f=predicted_high_f,
        fetched_at=datetime.now(timezone.utc).isoformat(),
        ensemble_members_f=None,
    )


def _base_params(**kw) -> Params:
    """Return a Params with use_monte_carlo=False for deterministic tests."""
    p = Params()
    # disable MC for deterministic, disable empirical ensemble
    return dataclasses.replace(
        p,
        use_monte_carlo=False,
        use_empirical_ensemble=False,
        **kw,
    )


class TestDataDrivenExclusionFiltersModel:
    """data_driven_model_exclusions={'NYC': {'icon_seamless'}} removes that model."""

    def test_n_models_is_two_when_one_excluded(self):
        td = _future_date()
        forecasts = [
            _forecast("NYC", td, "GFS", 75.0),
            _forecast("NYC", td, "icon_seamless", 65.0),  # should be excluded
            _forecast("NYC", td, "ECMWF", 75.0),
        ]
        params = _base_params(
            data_driven_model_exclusions={"NYC": {"icon_seamless"}}
        )
        fv, consensus_f, std_f, n_models = compute_fair_value(
            forecasts, "NYC", td, "above", 72.0, None, params,
            conn=None, use_mc=False,
        )
        assert n_models == 2, f"Expected 2 models after exclusion, got {n_models}"

    def test_consensus_excludes_icon_seamless(self):
        """Consensus should be ~75 (GFS+ECMWF avg), NOT ~71.67 (all three avg)."""
        td = _future_date()
        forecasts = [
            _forecast("NYC", td, "GFS", 75.0),
            _forecast("NYC", td, "icon_seamless", 60.0),  # pull consensus down if included
            _forecast("NYC", td, "ECMWF", 75.0),
        ]
        params = _base_params(
            data_driven_model_exclusions={"NYC": {"icon_seamless"}}
        )
        _, consensus_f, _, n_models = compute_fair_value(
            forecasts, "NYC", td, "above", 72.0, None, params,
            conn=None, use_mc=False,
        )
        # If icon_seamless excluded: consensus = (75+75)/2 = 75.0
        # If NOT excluded: consensus = (75+60+75)/3 = 70.0
        assert n_models == 2
        assert consensus_f == pytest.approx(75.0, abs=0.5), (
            f"consensus_f={consensus_f} — icon_seamless may not have been excluded"
        )


class TestHardcodedFallbackWhenNoData:
    """With empty data_driven_model_exclusions, SZX hardcoded exclusion still fires."""

    def test_icon_seamless_excluded_for_szx_by_hardcoded(self):
        td = _future_date()
        forecasts = [
            _forecast("SZX", td, "GFS", 90.0),
            _forecast("SZX", td, "icon_seamless", 70.0),  # hardcoded exclusion
            _forecast("SZX", td, "ECMWF", 90.0),
        ]
        # Empty data_driven_model_exclusions → hardcoded fallback should fire
        params = _base_params(data_driven_model_exclusions={})
        _, consensus_f, _, n_models = compute_fair_value(
            forecasts, "SZX", td, "above", 88.0, None, params,
            conn=None, use_mc=False,
        )
        # icon_seamless hardcoded out for SZX → only GFS + ECMWF remain
        assert n_models == 2
        assert consensus_f == pytest.approx(90.0, abs=0.5)

    def test_default_params_still_applies_hardcoded(self):
        """Params() with no explicit data_driven field triggers hardcoded fallback."""
        td = _future_date()
        forecasts = [
            _forecast("SZX", td, "GFS", 88.0),
            _forecast("SZX", td, "icon_seamless", 70.0),
        ]
        params = _base_params()  # no data_driven_model_exclusions kwarg at all
        _, _, _, n_models = compute_fair_value(
            forecasts, "SZX", td, "above", 85.0, None, params,
            conn=None, use_mc=False,
        )
        # icon_seamless excluded by hardcoded → only GFS remains
        assert n_models == 1


class TestDataDrivenOverridesHardcoded:
    """data_driven for SZX={'gfs_seamless'} → gfs_seamless excluded, icon_seamless NOT excluded."""

    def test_gfs_excluded_icon_not_excluded(self):
        td = _future_date()
        forecasts = [
            _forecast("SZX", td, "gfs_seamless", 90.0),  # data-driven excluded
            _forecast("SZX", td, "icon_seamless", 85.0),  # hardcoded exclusion, but data-driven overrides
            _forecast("SZX", td, "ECMWF", 85.0),
        ]
        params = _base_params(
            data_driven_model_exclusions={"SZX": {"gfs_seamless"}}
        )
        _, consensus_f, _, n_models = compute_fair_value(
            forecasts, "SZX", td, "above", 87.0, None, params,
            conn=None, use_mc=False,
        )
        # data-driven takes over: gfs_seamless excluded, icon_seamless kept
        # → icon_seamless + ECMWF remain = 2 models
        assert n_models == 2, f"Expected 2 models, got {n_models}"
        # consensus should be ~85 (icon_seamless + ECMWF), not 90
        assert consensus_f == pytest.approx(85.0, abs=1.0)


class TestAllExcludedReturnsNone:
    """When data-driven exclusions remove ALL models, fair_value is None."""

    def test_all_models_excluded_returns_none(self):
        td = _future_date()
        forecasts = [
            _forecast("NYC", td, "GFS", 75.0),
            _forecast("NYC", td, "ECMWF", 75.0),
        ]
        params = _base_params(
            data_driven_model_exclusions={"NYC": {"GFS", "ECMWF"}}
        )
        fv, _, _, n_models = compute_fair_value(
            forecasts, "NYC", td, "above", 72.0, None, params,
            conn=None, use_mc=False,
        )
        assert fv is None, f"Expected None when all models excluded, got {fv}"
        assert n_models == 0
