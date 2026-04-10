"""
Phase 2a — Comprehensive tests for compute_fair_value() and its sub-functions.

compute_fair_value() is THE money function. If it's wrong, every trade loses.
Tests cover every branch: market types, temperature scaling, ensemble paths,
analytic vs MC, bias correction injection, anomaly dampening, lead-time effects.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timezone, timedelta
from typing import Any

import pytest

from core.forecaster import (
    compute_fair_value,
    temperature_scale,
    dynamic_std_f,
    prob_above_threshold,
    monte_carlo_prob,
    empirical_prob_for_market,
    _compute_fair_value_for_market,
    empirical_std_f,
    brier_score,
    brier_decomposition,
)
from shared.params import Params
from shared.types import ModelForecast


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _params(**kw) -> Params:
    p = Params()
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def _forecast(
    city: str = "NYC",
    target_date: str = "2026-06-15",
    predicted_high_f: float = 75.0,
    model_name: str = "GFS",
    fetched_at: str = "",
    ensemble_members_f: list[float] | None = None,
) -> ModelForecast:
    if not fetched_at:
        fetched_at = datetime.now(timezone.utc).isoformat()
    return ModelForecast(
        model_name=model_name,
        city=city,
        target_date=target_date,
        predicted_high_f=predicted_high_f,
        fetched_at=fetched_at,
        ensemble_members_f=ensemble_members_f,
    )


def _future_date(days: int = 5) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


# ─────────────────────────────────────────────────────────────────────────────
# temperature_scale()
# ─────────────────────────────────────────────────────────────────────────────

class TestTemperatureScale:
    def test_identity_at_T_one(self):
        for p in [0.1, 0.3, 0.5, 0.7, 0.9]:
            assert temperature_scale(p, T=1.0) == pytest.approx(p, abs=1e-5)

    def test_T_less_than_one_sharpens_high_prob(self):
        # T < 1 → logit / T → larger logit → more extreme probability
        sharpened = temperature_scale(0.7, T=0.5)
        assert sharpened > 0.7

    def test_T_less_than_one_sharpens_low_prob(self):
        sharpened = temperature_scale(0.3, T=0.5)
        assert sharpened < 0.3

    def test_T_greater_than_one_smooths_toward_half(self):
        smoothed = temperature_scale(0.8, T=2.0)
        assert 0.5 < smoothed < 0.8

    def test_always_in_open_interval(self):
        for p in [0.001, 0.1, 0.5, 0.9, 0.999]:
            for T in [0.1, 0.5, 1.0, 2.0, 10.0]:
                result = temperature_scale(p, T)
                assert 0 < result < 1, f"p={p}, T={T} → {result}"

    def test_symmetry(self):
        """temperature_scale(p, T) + temperature_scale(1-p, T) ≈ 1."""
        for p in [0.2, 0.4, 0.6, 0.8]:
            for T in [0.5, 1.0, 1.5]:
                assert temperature_scale(p, T) + temperature_scale(1 - p, T) == pytest.approx(1.0, abs=1e-5)

    def test_extreme_T_does_not_overflow(self):
        # Should not raise, should return valid probability
        result_tiny = temperature_scale(0.7, T=0.001)
        result_huge = temperature_scale(0.7, T=1000.0)
        assert 0 < result_tiny < 1
        assert 0 < result_huge < 1


# ─────────────────────────────────────────────────────────────────────────────
# _compute_fair_value_for_market() — analytic CDF
# ─────────────────────────────────────────────────────────────────────────────

class TestComputeFairValueForMarket:
    """Hand-calculated tests using Gaussian CDF with ±0.5 rounding correction."""

    def test_above_consensus_above_threshold(self):
        # consensus=80, threshold=75, std=5
        # P(X >= 74.5) = P(Z >= (74.5-80)/5) = P(Z >= -1.1) = Φ(1.1)
        # Φ(1.1) ≈ 0.8643
        result = _compute_fair_value_for_market(80.0, "above", 75.0, None, 5.0)
        assert result is not None
        assert result == pytest.approx(0.8643, abs=0.005)

    def test_above_consensus_below_threshold(self):
        # consensus=70, threshold=75, std=5
        # P(X >= 74.5) = P(Z >= (74.5-70)/5) = P(Z >= 0.9) = 1 - Φ(0.9) ≈ 0.1841
        result = _compute_fair_value_for_market(70.0, "above", 75.0, None, 5.0)
        assert result is not None
        assert result == pytest.approx(0.1841, abs=0.005)

    def test_below_market_type(self):
        # consensus=70, threshold=75, std=5
        # P(X <= 75.5) = P(Z <= (75.5-70)/5) = P(Z <= 1.1) = Φ(1.1) ≈ 0.8643
        result = _compute_fair_value_for_market(70.0, "below", 75.0, None, 5.0)
        assert result is not None
        assert result == pytest.approx(0.8643, abs=0.005)

    def test_band_market(self):
        # consensus=75, low=72, high=78, std=5
        # P(71.5 <= X <= 78.5) = Φ((78.5-75)/5) - Φ((71.5-75)/5)
        # = Φ(0.7) - Φ(-0.7) ≈ 0.7580 - 0.2420 = 0.5160
        result = _compute_fair_value_for_market(75.0, "band", 78.0, 72.0, 5.0)
        assert result is not None
        assert result == pytest.approx(0.5160, abs=0.005)

    def test_above_at_threshold_is_near_half(self):
        # consensus exactly at threshold (with ±0.5): P(X >= 74.5) at consensus=75
        # = P(Z >= -0.1) ≈ 0.5398
        result = _compute_fair_value_for_market(75.0, "above", 75.0, None, 5.0)
        assert result is not None
        assert 0.50 < result < 0.60

    def test_zero_std_returns_none(self):
        result = _compute_fair_value_for_market(80.0, "above", 75.0, None, 0.0)
        assert result is None

    def test_band_missing_low_returns_none(self):
        result = _compute_fair_value_for_market(75.0, "band", 78.0, None, 5.0)
        assert result is None

    def test_above_missing_high_returns_none(self):
        result = _compute_fair_value_for_market(75.0, "above", None, None, 5.0)
        assert result is None

    def test_result_clamped_to_0_01_0_99(self):
        # Extreme consensus far above threshold — should not return exactly 1.0
        result = _compute_fair_value_for_market(200.0, "above", 75.0, None, 5.0)
        assert result is not None
        assert result == pytest.approx(0.99)

    def test_band_narrow_less_than_wide(self):
        # Narrow band (1°F wide) should have lower probability than wide band (10°F wide)
        narrow = _compute_fair_value_for_market(75.0, "band", 76.0, 74.0, 5.0)
        wide = _compute_fair_value_for_market(75.0, "band", 80.0, 70.0, 5.0)
        assert narrow is not None and wide is not None
        assert narrow < wide


# ─────────────────────────────────────────────────────────────────────────────
# monte_carlo_prob()
# ─────────────────────────────────────────────────────────────────────────────

class TestMonteCarloProb:
    def test_above_high_consensus_is_high_prob(self):
        # consensus far above threshold → high P(YES)
        result = monte_carlo_prob([85.0], "above", 75.0, None, sigma=5.0, seed=42)
        assert result > 0.85

    def test_above_low_consensus_is_low_prob(self):
        result = monte_carlo_prob([60.0], "above", 75.0, None, sigma=5.0, seed=42)
        assert result < 0.20

    def test_below_market_type(self):
        # consensus=65, threshold=75, below → high P(YES)
        result = monte_carlo_prob([65.0], "below", 75.0, None, sigma=5.0, seed=42)
        assert result > 0.85

    def test_band_market(self):
        # consensus inside band → should be meaningful probability
        result = monte_carlo_prob([75.0], "band", 78.0, 72.0, sigma=3.0, seed=42)
        assert 0.3 < result < 0.9

    def test_empty_model_forecasts_returns_half(self):
        result = monte_carlo_prob([], "above", 75.0, None, sigma=5.0)
        assert result == 0.5

    def test_multiple_models(self):
        # Two models — should still return valid probability
        result = monte_carlo_prob([74.0, 76.0], "above", 75.0, None, sigma=5.0, seed=42)
        assert 0.01 <= result <= 0.99

    def test_result_clamped_to_0_01_0_99(self):
        # Extreme inputs
        result = monte_carlo_prob([200.0], "above", 75.0, None, sigma=1.0, seed=42)
        assert result <= 0.99
        result2 = monte_carlo_prob([0.0], "above", 75.0, None, sigma=1.0, seed=42)
        assert result2 >= 0.01

    def test_mc_and_analytic_agree_within_tolerance(self):
        # For a single model with 2000 samples, MC should be within 3% of analytic
        analytic = _compute_fair_value_for_market(80.0, "above", 75.0, None, 5.0)
        mc = monte_carlo_prob([80.0], "above", 75.0, None, sigma=5.0, n_samples=5000, seed=0)
        assert abs(mc - analytic) < 0.04, f"MC={mc:.4f}, analytic={analytic:.4f}"

    def test_seed_reproducibility(self):
        r1 = monte_carlo_prob([75.0], "above", 72.0, None, sigma=4.0, seed=99)
        r2 = monte_carlo_prob([75.0], "above", 72.0, None, sigma=4.0, seed=99)
        assert r1 == r2


# ─────────────────────────────────────────────────────────────────────────────
# empirical_prob_for_market()
# ─────────────────────────────────────────────────────────────────────────────

class TestEmpiricalProbForMarket:
    def test_above_all_above_threshold(self):
        samples = [80.0, 82.0, 84.0]  # all >= 74.5
        result = empirical_prob_for_market(samples, "above", 74.0, None)
        assert result == pytest.approx(0.99)  # clamped

    def test_above_none_above_threshold(self):
        samples = [60.0, 62.0, 64.0]  # all < 74.5
        result = empirical_prob_for_market(samples, "above", 75.0, None)
        assert result == pytest.approx(0.01)  # clamped

    def test_below_market_type(self):
        samples = [70.0, 72.0, 74.0]  # all <= 75.5
        result = empirical_prob_for_market(samples, "below", 75.0, None)
        assert result == pytest.approx(0.99)

    def test_band_samples_inside(self):
        samples = [73.0, 74.0, 75.0, 76.0, 77.0]  # all in [71.5, 78.5]
        result = empirical_prob_for_market(samples, "band", 78.0, 72.0)
        assert result == pytest.approx(0.99)

    def test_band_samples_outside(self):
        samples = [60.0, 90.0]  # none in band
        result = empirical_prob_for_market(samples, "band", 78.0, 72.0)
        assert result == pytest.approx(0.01)

    def test_empty_returns_none(self):
        result = empirical_prob_for_market([], "above", 75.0, None)
        assert result is None

    def test_mixed_result(self):
        # 3 of 4 above threshold
        samples = [74.0, 76.0, 78.0, 80.0]  # high_f=75, so threshold is 74.5
        result = empirical_prob_for_market(samples, "above", 75.0, None)
        assert result == pytest.approx(0.75, abs=0.02)


# ─────────────────────────────────────────────────────────────────────────────
# dynamic_std_f()
# ─────────────────────────────────────────────────────────────────────────────

class TestDynamicStdF:
    def test_lead_time_increases_std(self):
        std_24h = dynamic_std_f("NYC", "2026-06-15", 0.0, 24.0, 4.0)
        std_96h = dynamic_std_f("NYC", "2026-06-15", 0.0, 96.0, 4.0)
        assert std_96h > std_24h

    def test_model_spread_increases_std(self):
        std_no_spread = dynamic_std_f("NYC", "2026-06-15", 0.0, 24.0, 4.0)
        std_high_spread = dynamic_std_f("NYC", "2026-06-15", 5.0, 24.0, 4.0)
        assert std_high_spread > std_no_spread

    def test_summer_months_get_boost(self):
        std_jan = dynamic_std_f("NYC", "2026-01-15", 0.0, 24.0, 4.0)
        std_jul = dynamic_std_f("NYC", "2026-07-15", 0.0, 24.0, 4.0)
        # July (summer) should have higher std
        assert std_jul > std_jan

    def test_never_below_base_std(self):
        base = 4.0
        result = dynamic_std_f("NYC", "2026-01-15", 0.0, 1.0, base)
        assert result >= base

    def test_lead_cap_at_3f(self):
        # Very long lead time: cap at +3°F
        std_200h = dynamic_std_f("NYC", "2026-06-15", 0.0, 200.0, 4.0)
        std_300h = dynamic_std_f("NYC", "2026-06-15", 0.0, 300.0, 4.0)
        # Both should be capped — difference should be small or zero
        assert abs(std_200h - std_300h) < 0.1

    def test_no_conn_still_works(self):
        result = dynamic_std_f("NYC", "2026-06-15", 1.0, 48.0, 4.0, conn=None)
        assert result >= 4.0


# ─────────────────────────────────────────────────────────────────────────────
# compute_fair_value() — the main function
# ─────────────────────────────────────────────────────────────────────────────

class TestComputeFairValue:
    """Tests for the canonical fair value function."""

    def test_no_forecasts_returns_none(self):
        params = _params(base_std_f=5.0)
        fair, consensus, std, n = compute_fair_value(
            [], "NYC", "2026-06-15", "above", 75.0, None, params, use_mc=False
        )
        assert fair is None
        assert n == 0

    def test_wrong_city_returns_none(self):
        f = _forecast(city="DAL")
        params = _params(base_std_f=5.0)
        fair, _, _, n = compute_fair_value(
            [f], "NYC", "2026-06-15", "above", 75.0, None, params, use_mc=False
        )
        assert fair is None
        assert n == 0

    def test_wrong_date_returns_none(self):
        f = _forecast(target_date="2026-07-01")
        params = _params(base_std_f=5.0)
        fair, _, _, n = compute_fair_value(
            [f], "NYC", "2026-06-15", "above", 75.0, None, params, use_mc=False
        )
        assert fair is None

    def test_above_market_single_forecast_analytic(self):
        # consensus=80, threshold=75, std≈4 (base) → P should be > 0.8
        f = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=80.0)
        params = _params(base_std_f=4.0, temp_scaling_T=1.0, use_empirical_ensemble=False)
        fair, consensus, std, n = compute_fair_value(
            [f], "NYC", f.target_date, "above", 75.0, None, params, use_mc=False
        )
        assert fair is not None
        assert n == 1
        assert fair > 0.75
        assert consensus == pytest.approx(80.0)

    def test_below_market_type(self):
        f = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=68.0)
        params = _params(base_std_f=4.0, temp_scaling_T=1.0, use_empirical_ensemble=False)
        fair, _, _, n = compute_fair_value(
            [f], "NYC", f.target_date, "below", 75.0, None, params, use_mc=False
        )
        assert fair is not None
        assert fair > 0.80  # consensus well below threshold → high P(below)

    def test_band_market_type(self):
        f = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=75.0)
        params = _params(base_std_f=4.0, temp_scaling_T=1.0, use_empirical_ensemble=False)
        fair, _, _, n = compute_fair_value(
            [f], "NYC", f.target_date, "band", 78.0, 72.0, params, use_mc=False
        )
        assert fair is not None
        assert 0.01 <= fair <= 0.99

    def test_result_always_in_01_range(self):
        for high_f in [50.0, 70.0, 80.0, 90.0, 110.0]:
            f = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=high_f)
            params = _params(base_std_f=4.0, use_empirical_ensemble=False)
            fair, _, _, _ = compute_fair_value(
                [f], "NYC", f.target_date, "above", 75.0, None, params, use_mc=False
            )
            if fair is not None:
                assert 0.01 <= fair <= 0.99, f"high_f={high_f} → fair={fair}"

    def test_temp_scaling_T_sharpens_when_below_one(self):
        f = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=80.0)
        date = f.target_date

        params_flat = _params(base_std_f=4.0, temp_scaling_T=1.0, use_empirical_ensemble=False)
        params_sharp = _params(base_std_f=4.0, temp_scaling_T=0.5, use_empirical_ensemble=False)

        fair_flat, _, _, _ = compute_fair_value(
            [f], "NYC", date, "above", 75.0, None, params_flat, use_mc=False
        )
        fair_sharp, _, _, _ = compute_fair_value(
            [f], "NYC", date, "above", 75.0, None, params_sharp, use_mc=False
        )
        assert fair_flat is not None and fair_sharp is not None
        # T=0.5 → sharpens high prob → sharper result should be more extreme
        assert fair_sharp > fair_flat

    def test_temp_scaling_T_smooths_when_above_one(self):
        f = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=82.0)
        date = f.target_date

        params_flat = _params(base_std_f=4.0, temp_scaling_T=1.0, use_empirical_ensemble=False)
        params_smooth = _params(base_std_f=4.0, temp_scaling_T=2.0, use_empirical_ensemble=False)

        fair_flat, _, _, _ = compute_fair_value(
            [f], "NYC", date, "above", 75.0, None, params_flat, use_mc=False
        )
        fair_smooth, _, _, _ = compute_fair_value(
            [f], "NYC", date, "above", 75.0, None, params_smooth, use_mc=False
        )
        assert fair_flat is not None and fair_smooth is not None
        # T=2 → smooths toward 0.5 → smooth result should be less extreme
        assert fair_smooth < fair_flat

    def test_multiple_models_uses_mean(self):
        # Two models: one high, one low — should average
        f1 = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=78.0, model_name="GFS")
        f2 = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=72.0, model_name="ECMWF")
        params = _params(base_std_f=4.0, use_empirical_ensemble=False)

        fair_combined, consensus, _, n = compute_fair_value(
            [f1, f2], "NYC", f1.target_date, "above", 75.0, None, params, use_mc=False
        )
        # Consensus should be mean of (78, 72) = 75
        assert n == 2
        assert consensus == pytest.approx(75.0, abs=0.1)
        assert fair_combined is not None

    def test_return_structure(self):
        f = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=75.0)
        params = _params(base_std_f=4.0, use_empirical_ensemble=False)
        result = compute_fair_value(
            [f], "NYC", f.target_date, "above", 75.0, None, params, use_mc=False
        )
        assert len(result) == 4
        fair, consensus, std, n = result
        assert isinstance(fair, float) or fair is None
        assert isinstance(consensus, float)
        assert isinstance(std, float)
        assert isinstance(n, int)

    def test_std_returned_is_positive(self):
        f = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=75.0)
        params = _params(base_std_f=4.0, use_empirical_ensemble=False)
        _, _, std, _ = compute_fair_value(
            [f], "NYC", f.target_date, "above", 75.0, None, params, use_mc=False
        )
        assert std > 0

    def test_as_of_time_affects_lead_hours(self):
        """Using a far-future as_of_time gives shorter lead → smaller std."""
        date = _future_date(10)
        f = _forecast(city="NYC", target_date=date, predicted_high_f=75.0)
        params = _params(base_std_f=4.0, temp_scaling_T=1.0, use_empirical_ensemble=False)

        # As-of NOW → long lead
        now = datetime.now(timezone.utc)
        _, _, std_long, _ = compute_fair_value(
            [f], "NYC", date, "above", 75.0, None, params, use_mc=False, as_of_time=now
        )

        # As-of 9 days from now → only 1 day lead
        near_future = now + timedelta(days=9)
        _, _, std_short, _ = compute_fair_value(
            [f], "NYC", date, "above", 75.0, None, params, use_mc=False, as_of_time=near_future
        )

        assert std_long > std_short, f"Expected std_long={std_long} > std_short={std_short}"

    def test_empirical_ensemble_path(self):
        """When ensemble_members_f is provided, use empirical rank probabilities."""
        # Members all above 74.5 → P(YES) ≈ 0.99
        members = [76.0, 77.0, 78.0, 79.0, 80.0]
        f = _forecast(
            city="NYC",
            target_date=_future_date(3),
            predicted_high_f=78.0,
            ensemble_members_f=members,
        )
        params = _params(base_std_f=4.0, use_empirical_ensemble=True, temp_scaling_T=1.0)
        fair, _, _, n = compute_fair_value(
            [f], "NYC", f.target_date, "above", 75.0, None, params, use_mc=False
        )
        assert fair is not None
        assert fair >= 0.9

    def test_empirical_ensemble_below_path(self):
        """Empirical ensemble for below market."""
        members = [70.0, 71.0, 72.0, 73.0, 74.0]  # all <= 75.5
        f = _forecast(
            city="NYC",
            target_date=_future_date(3),
            predicted_high_f=72.0,
            ensemble_members_f=members,
        )
        params = _params(base_std_f=4.0, use_empirical_ensemble=True, temp_scaling_T=1.0)
        fair, _, _, _ = compute_fair_value(
            [f], "NYC", f.target_date, "below", 75.0, None, params, use_mc=False
        )
        assert fair is not None
        assert fair >= 0.9

    def test_use_mc_true_gives_valid_result(self):
        f = _forecast(city="NYC", target_date=_future_date(3), predicted_high_f=78.0)
        params = _params(
            base_std_f=4.0, temp_scaling_T=1.0,
            use_empirical_ensemble=False, monte_carlo_samples=500
        )
        fair, _, _, n = compute_fair_value(
            [f], "NYC", f.target_date, "above", 75.0, None, params, use_mc=True
        )
        assert fair is not None
        assert 0.01 <= fair <= 0.99

    def test_bias_table_injection_shifts_probability(self):
        """Injecting a positive bias table should shift the probability upward."""
        date = _future_date(3)
        f = _forecast(city="NYC", target_date=date, predicted_high_f=74.0)
        params = _params(base_std_f=4.0, use_empirical_ensemble=False, temp_scaling_T=1.0)

        fair_no_bias, _, _, _ = compute_fair_value(
            [f], "NYC", date, "above", 75.0, None, params, use_mc=False
        )

        # Positive bias: model runs +5°F cold → add 5°F correction
        # bias_table format: {city: {model_name: bias_value}}
        # apply_bias subtracts the bias: corrected = predicted - bias
        # So negative bias means corrected = predicted - (-5) = predicted + 5
        bias_table = {"NYC": {"GFS": -5.0}}
        fair_with_bias, _, _, _ = compute_fair_value(
            [f], "NYC", date, "above", 75.0, None, params, use_mc=False,
            bias_table=bias_table
        )

        assert fair_no_bias is not None and fair_with_bias is not None
        # After bias correction, effective consensus = 74+5=79 > 75, so higher P(above)
        assert fair_with_bias > fair_no_bias


# ─────────────────────────────────────────────────────────────────────────────
# empirical_std_f()
# ─────────────────────────────────────────────────────────────────────────────

class TestEmpiricalStdF:
    def test_no_conn_returns_fallback(self):
        result = empirical_std_f("NYC", conn=None, fallback=5.0)
        assert result == 5.0

    def test_no_data_returns_fallback(self, tmp_path):
        import sqlite3
        from state.db import init_db
        conn = init_db(tmp_path / "t.db")
        result = empirical_std_f("NYC", conn, fallback=5.0)
        assert result == 5.0

    def test_returns_at_least_one(self, tmp_path):
        """empirical_std_f should always return >= 1.0."""
        from state.db import init_db
        conn = init_db(tmp_path / "t.db")
        # Insert minimal settlement data
        for i in range(12):
            conn.execute(
                "INSERT OR IGNORE INTO settlement_cache (city, target_date, actual_high_f, station) "
                "VALUES (?, ?, ?, ?)",
                ("NYC", f"2025-{i+1:02d}-01", 75.0 + i, "KNYC"),
            )
        conn.commit()
        result = empirical_std_f("NYC", conn, fallback=5.0)
        assert result >= 1.0


# ─────────────────────────────────────────────────────────────────────────────
# brier_score() and brier_decomposition()
# ─────────────────────────────────────────────────────────────────────────────

class TestBrierScore:
    def test_perfect_prediction(self):
        assert brier_score(1.0, 1.0) == pytest.approx(0.0)
        assert brier_score(0.0, 0.0) == pytest.approx(0.0)

    def test_worst_prediction(self):
        assert brier_score(1.0, 0.0) == pytest.approx(1.0)
        assert brier_score(0.0, 1.0) == pytest.approx(1.0)

    def test_uncertain_half(self):
        assert brier_score(0.5, 1.0) == pytest.approx(0.25)
        assert brier_score(0.5, 0.0) == pytest.approx(0.25)


class TestBrierDecomposition:
    def test_returns_required_keys(self):
        result = brier_decomposition([0.6, 0.7, 0.4], [1.0, 1.0, 0.0])
        assert "brier" in result
        assert "reliability" in result
        assert "resolution" in result
        assert "uncertainty" in result
        assert "brier_index" in result

    def test_empty_list_returns_defaults(self):
        result = brier_decomposition([], [])
        assert result["brier"] == 0.25

    def test_perfect_calibration_zero_reliability(self):
        # Perfectly calibrated: predict 0.0 for all negatives, 1.0 for all positives
        preds = [1.0] * 10 + [0.0] * 10
        outcomes = [1.0] * 10 + [0.0] * 10
        result = brier_decomposition(preds, outcomes)
        assert result["brier"] == pytest.approx(0.0, abs=1e-6)

    def test_brier_index_0_to_100(self):
        result = brier_decomposition([0.5] * 20, [1.0] * 10 + [0.0] * 10)
        assert 0 <= result["brier_index"] <= 100


# ─────────────────────────────────────────────────────────────────────────────
# prob_above_threshold()
# ─────────────────────────────────────────────────────────────────────────────

class TestProbAboveThreshold:
    def test_consensus_above_threshold_gives_high_prob(self):
        # consensus=80, threshold=75, std=5
        p = prob_above_threshold(80.0, 75.0, 5.0, temp_T=1.0)
        assert p > 0.80

    def test_consensus_below_threshold_gives_low_prob(self):
        p = prob_above_threshold(65.0, 75.0, 5.0, temp_T=1.0)
        assert p < 0.20

    def test_zero_std_consensus_above_returns_near_one(self):
        p = prob_above_threshold(80.0, 75.0, 0.0, temp_T=1.0)
        assert p > 0.99

    def test_zero_std_consensus_below_returns_near_zero(self):
        p = prob_above_threshold(70.0, 75.0, 0.0, temp_T=1.0)
        assert p < 0.01

    def test_result_always_in_open_interval(self):
        for consensus in [60.0, 70.0, 75.0, 80.0, 90.0]:
            p = prob_above_threshold(consensus, 75.0, 5.0)
            assert 0 < p < 1
