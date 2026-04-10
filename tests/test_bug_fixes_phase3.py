"""
Phase 3 regression tests — ensemble features.

Written BEFORE implementation so they fail first; all must pass after.
"""
from __future__ import annotations

import statistics

import pytest


# ─────────────────────────────────────────────────────────────────────────────
# Feature 1: ensemble_fraction_prob — non-parametric shadow probability
# ─────────────────────────────────────────────────────────────────────────────

class TestEnsembleFractionProb:
    """Laplace-smoothed fraction of ensemble members satisfying market condition."""

    def test_all_above_threshold_gives_high_prob(self):
        """30 members all above threshold → > 0.90."""
        from core.forecaster import ensemble_fraction_prob
        members = [80.0] * 30  # all well above 65°F threshold
        p = ensemble_fraction_prob(members, 65.0, "above")
        assert p is not None
        assert p > 0.90

    def test_all_below_threshold_gives_low_prob(self):
        """30 members all below threshold → < 0.10."""
        from core.forecaster import ensemble_fraction_prob
        members = [50.0] * 30  # all below 65°F threshold
        p = ensemble_fraction_prob(members, 65.0, "above")
        assert p is not None
        assert p < 0.10

    def test_fifty_fifty_split_gives_near_half(self):
        """Half above, half below → ≈ 0.50."""
        from core.forecaster import ensemble_fraction_prob
        members = [60.0] * 15 + [70.0] * 15  # 15 below, 15 above 65°F
        p = ensemble_fraction_prob(members, 65.0, "above")
        assert p is not None
        assert abs(p - 0.5) < 0.10

    def test_laplace_smoothing_prevents_exact_one(self):
        """Even 30/30 above threshold: Laplace gives (30+1)/(30+2) < 1.0."""
        from core.forecaster import ensemble_fraction_prob
        members = [80.0] * 30
        p = ensemble_fraction_prob(members, 65.0, "above")
        assert p is not None
        assert p < 1.0
        assert p == pytest.approx(31 / 32, abs=1e-9)

    def test_laplace_smoothing_prevents_exact_zero(self):
        """Even 0/30 above threshold: Laplace gives (0+1)/(30+2) > 0."""
        from core.forecaster import ensemble_fraction_prob
        members = [50.0] * 30
        p = ensemble_fraction_prob(members, 65.0, "above")
        assert p is not None
        assert p > 0.0
        assert p == pytest.approx(1 / 32, abs=1e-9)

    def test_fewer_than_10_members_returns_none(self):
        """< 10 members → not enough data → return None."""
        from core.forecaster import ensemble_fraction_prob
        assert ensemble_fraction_prob([75.0] * 9, 65.0, "above") is None
        assert ensemble_fraction_prob([75.0] * 0, 65.0, "above") is None
        assert ensemble_fraction_prob([75.0] * 1, 65.0, "above") is None

    def test_exactly_10_members_returns_value(self):
        """Exactly 10 members is the minimum to return a result."""
        from core.forecaster import ensemble_fraction_prob
        p = ensemble_fraction_prob([80.0] * 10, 65.0, "above")
        assert p is not None

    def test_below_market_type(self):
        """For 'below' market: members below threshold → high probability."""
        from core.forecaster import ensemble_fraction_prob
        members = [60.0] * 30  # all below 65°F
        p = ensemble_fraction_prob(members, 65.0, "below")
        assert p is not None
        assert p > 0.90

    def test_boundary_rounding(self):
        """Members at exactly threshold±0.5 count as YES (boundary included)."""
        from core.forecaster import ensemble_fraction_prob
        # For "above": count x >= threshold - 0.5
        members = [64.5] * 20 + [60.0] * 10  # 20 at boundary, 10 below
        p = ensemble_fraction_prob(members, 65.0, "above")
        assert p is not None
        # 20 hits → (20+1)/(30+2) ≈ 0.656
        assert p == pytest.approx(21 / 32, abs=1e-9)


# ─────────────────────────────────────────────────────────────────────────────
# Feature 2: ensemble_std_f in compute_forecast_confidence
# ─────────────────────────────────────────────────────────────────────────────

class TestEnsembleStdConfidence:
    """Tight ensembles boost confidence; wide ones halve it."""

    def test_tight_ensemble_boosts_confidence(self):
        """std < 2°F → confidence higher than no ensemble info."""
        from core.forecaster import compute_forecast_confidence
        conf_no_ens = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC")
        conf_tight  = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                                   ensemble_std_f=1.5)
        assert conf_tight > conf_no_ens

    def test_wide_ensemble_halves_confidence(self):
        """std > 6°F → confidence ≤ half of baseline (no ensemble info)."""
        from core.forecaster import compute_forecast_confidence
        conf_base = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC")
        conf_wide = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                                ensemble_std_f=7.0)
        assert conf_wide <= conf_base * 0.55  # halved with small tolerance

    def test_tight_ensemble_higher_than_wide(self):
        """Tight (1°F) > baseline > wide (8°F) — monotone ordering."""
        from core.forecaster import compute_forecast_confidence
        conf_tight = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                                  ensemble_std_f=1.0)
        conf_wide  = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                                  ensemble_std_f=8.0)
        assert conf_tight > conf_wide

    def test_none_ensemble_std_unchanged_behavior(self):
        """When ensemble_std_f=None (default), output is unchanged from old signature."""
        from core.forecaster import compute_forecast_confidence
        conf_old = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC")
        conf_new = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                               ensemble_std_f=None)
        assert conf_old == conf_new


# ─────────────────────────────────────────────────────────────────────────────
# Feature 3: Gaussian/ensemble disagreement → confidence penalty
# ─────────────────────────────────────────────────────────────────────────────

class TestEnsembleDisagreementPenalty:
    """When Gaussian and ensemble fraction disagree > 15%, confidence is reduced."""

    def test_small_disagreement_no_penalty(self):
        """5% disagreement → same as no disagreement."""
        from core.forecaster import compute_forecast_confidence
        conf_agree    = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                                    ensemble_disagree=0.0)
        conf_small    = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                                    ensemble_disagree=0.05)
        assert conf_small == conf_agree

    def test_large_disagreement_reduces_confidence(self):
        """20% disagreement → confidence is lower than baseline."""
        from core.forecaster import compute_forecast_confidence
        conf_base    = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                                   ensemble_disagree=None)
        conf_disagree = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                                    ensemble_disagree=0.20)
        assert conf_disagree < conf_base

    def test_disagreement_threshold_is_15_percent(self):
        """Exactly 15% disagreement is the boundary: 14% no penalty, 16% penalty."""
        from core.forecaster import compute_forecast_confidence
        conf_below = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                                 ensemble_disagree=0.14)
        conf_above = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                                 ensemble_disagree=0.16)
        assert conf_above < conf_below

    def test_none_disagreement_unchanged_behavior(self):
        """ensemble_disagree=None (default) → unchanged from old behavior."""
        from core.forecaster import compute_forecast_confidence
        conf_old = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC")
        conf_new = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 24, "NYC",
                                               ensemble_disagree=None)
        assert conf_old == conf_new


# ─────────────────────────────────────────────────────────────────────────────
# Feature 4: Dynamic uncertainty uses ensemble spread as base_std_f
# ─────────────────────────────────────────────────────────────────────────────

class TestDynamicUncertaintyFromEnsemble:
    """compute_fair_value uses ensemble spread as base_std_f when available."""

    def _forecasts_with_members(self, members: list[float], high_f: float = 75.0):
        """Build minimal forecast list with ensemble members."""
        from shared.types import ModelForecast
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        return [ModelForecast(
            model_name="GFS", city="NYC", target_date="2026-06-01",
            predicted_high_f=high_f, predicted_low_f=None,
            confidence=None, ensemble_members_f=members,
            run_id="test_run", publish_time=now, source_url="url", fetched_at=now,
        )]

    def test_std_f_uses_ensemble_spread_as_base(self):
        """With 30 ensemble members at std=4°F, returned std_f should be ≥ 4.0."""
        from core.forecaster import compute_fair_value
        from shared.params import PARAMS
        import dataclasses
        p = dataclasses.replace(PARAMS, base_std_f=2.0)  # static base is 2°F

        # Ensemble with std ≈ 4°F
        members = [72.0 + i * 0.28 for i in range(30)]  # spread ≈ 4°F
        ens_std = statistics.stdev(members)
        forecasts = self._forecasts_with_members(members, high_f=75.0)

        _, _, std_f, _ = compute_fair_value(
            forecasts, "NYC", "2026-06-01", "above", 75.0, None, p
        )
        # std_f must reflect ensemble spread (≥ ensemble std, with floor 1.5°F)
        assert std_f >= ens_std * 0.9, f"std_f={std_f} should be ≥ ensemble_std={ens_std}"

    def test_std_f_floor_is_1_5_degrees(self):
        """Very tight ensemble (std=0.3°F): floor of 1.5°F must apply."""
        from core.forecaster import compute_fair_value
        from shared.params import PARAMS
        import dataclasses
        p = dataclasses.replace(PARAMS, base_std_f=5.0)

        # Very tight ensemble
        members = [75.0 + i * 0.01 for i in range(30)]  # std ≈ 0.09°F
        forecasts = self._forecasts_with_members(members, high_f=75.0)

        _, _, std_f, _ = compute_fair_value(
            forecasts, "NYC", "2026-06-01", "above", 75.0, None, p
        )
        assert std_f >= 1.5, f"Floor of 1.5°F must apply, got std_f={std_f}"

    def test_without_ensemble_uses_static_base(self):
        """Without ensemble members, std_f is derived from static base_std_f."""
        from core.forecaster import compute_fair_value
        from shared.params import PARAMS
        import dataclasses
        p = dataclasses.replace(PARAMS, base_std_f=3.0)

        from shared.types import ModelForecast
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        forecasts = [ModelForecast(
            model_name="GFS", city="NYC", target_date="2026-06-01",
            predicted_high_f=75.0, predicted_low_f=None,
            confidence=None, ensemble_members_f=None,
            run_id="test", publish_time=now, source_url="url", fetched_at=now,
        )]

        _, _, std_f, _ = compute_fair_value(
            forecasts, "NYC", "2026-06-01", "above", 75.0, None, p
        )
        # Without ensemble, std_f should be ≥ base_std_f (dynamic adjustments only up)
        assert std_f >= p.base_std_f
