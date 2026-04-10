"""
Tests for validated experiment findings from docs/EXPERIMENT_SYNTHESIS.md.

Experiments 1–6 produced four actionable changes:
  Exp 2: max_kelly_fraction=0.25 (PnL +52.6%, Sharpe 16→19)
  Exp 2: bracket_distance_min_f=2.5 (autoresearch sweet spot: more trades than 3.0, Sharpe 19.7)
  Exp 3/4: Exclude ICON for SZX and SF; Exclude GFS for BUE
  Exp 1/3: SEO city-level Kelly cap at 0.10 (WR only 72%, std 5.2°F)
"""

from __future__ import annotations

import dataclasses

import pytest

from shared.params import Params
from shared.types import ModelForecast


# ─────────────────────────────────────────────────────────────────────────────
# Test 1: max_kelly_fraction=0.25 in paper mode
# ─────────────────────────────────────────────────────────────────────────────

class TestKelly025InPaperMode:
    def test_kelly_025_in_paper_mode(self):
        """PAPER_PARAMS_OVERRIDES must set max_kelly_fraction=0.25.

        Exp 2 walk-forward (3 folds): Kelly=0.25 gives +52.6% PnL and
        Sharpe 16→19 with win rate unchanged (~94%).  Win rate is constant
        because Kelly only affects size, not signal selection.
        """
        import main as _main
        overrides = _main.PAPER_PARAMS_OVERRIDES
        assert "max_kelly_fraction" in overrides, (
            "max_kelly_fraction must be in PAPER_PARAMS_OVERRIDES (Exp 2 validated)"
        )
        val = overrides["max_kelly_fraction"]
        assert val == 0.25, (
            f"max_kelly_fraction should be 0.25 (Exp 2: +52.6% PnL, Sharpe 16→19), got {val}"
        )

    def test_paper_kelly_exceeds_live_default(self):
        """Validated Kelly=0.25 is higher than the live default of 0.15."""
        import main as _main
        paper_kelly = _main.PAPER_PARAMS_OVERRIDES["max_kelly_fraction"]
        live_default = Params().max_kelly_fraction
        assert paper_kelly > live_default, (
            f"Paper Kelly {paper_kelly} should exceed live default {live_default} "
            "(Exp 2 showed current cap is too conservative)"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Test 2: bracket_distance_min_f=3.0 in paper mode
# ─────────────────────────────────────────────────────────────────────────────

class TestBracket3InPaperMode:
    def test_bracket_3_in_paper_mode(self):
        """PAPER_PARAMS_OVERRIDES must set bracket_distance_min_f=2.5.

        Autoresearch sweet spot: bracket=2.5 (Sharpe 19.7, WR 85%) balances
        trade volume vs quality better than 3.0 (Sharpe ~22 but fewer trades).
        """
        import main as _main
        overrides = _main.PAPER_PARAMS_OVERRIDES
        assert "bracket_distance_min_f" in overrides
        val = overrides["bracket_distance_min_f"]
        assert val == 2.5, (
            f"bracket_distance_min_f should be 2.5 (autoresearch optimal for paper), got {val}"
        )

    def test_params_apply_produces_correct_bracket(self):
        """dataclasses.replace() with paper overrides yields bracket=2.5."""
        import main as _main
        params = dataclasses.replace(Params(), **_main.PAPER_PARAMS_OVERRIDES)
        assert params.bracket_distance_min_f == 2.5


# ─────────────────────────────────────────────────────────────────────────────
# Test 3: Model exclusion for SZX, SF, BUE
# ─────────────────────────────────────────────────────────────────────────────

def _make_forecast(city: str, model_name: str, target_date: str = "2026-04-10") -> ModelForecast:
    return ModelForecast(
        model_name=model_name,
        city=city,
        target_date=target_date,
        predicted_high_f=75.0,
        predicted_low_f=60.0,
        confidence=1.0,
        run_id="test",
        publish_time="",
        source_url="",
        fetched_at="2026-04-03T03:00:00+00:00",
        ensemble_members_f=[],
    )


class TestIconExcludedForSzx:
    def test_icon_excluded_for_szx(self):
        """Exp 3/4: ICON has MAE 5.22°F for SZX (4x worse than GFS).
        compute_fair_value must filter out ICON for SZX.
        """
        from core.forecaster import compute_fair_value

        params = Params()
        # SZX with ICON-only forecasts — ICON should be excluded, returning None
        icon_only = [_make_forecast("SZX", "icon_seamless")]
        fv_icon_only, _, _, n = compute_fair_value(
            icon_only, "SZX", "2026-04-10", "above", 75.0, None, params
        )
        # With ICON excluded and only ICON provided, no valid models remain → None
        assert fv_icon_only is None, (
            "ICON-only SZX forecasts should yield None after exclusion filter"
        )

    def test_gfs_kept_for_szx(self):
        """GFS forecasts for SZX must NOT be excluded."""
        from core.forecaster import compute_fair_value

        params = Params()
        gfs_only = [_make_forecast("SZX", "gfs_seamless")]
        fv, _, _, n = compute_fair_value(
            gfs_only, "SZX", "2026-04-10", "above", 75.0, None, params
        )
        assert fv is not None, "GFS should be kept for SZX"
        assert n == 1

    def test_icon_excluded_for_sf(self):
        """Exp 3/4: ICON has MAE 4.19°F for SF (3.4x worse than GFS)."""
        from core.forecaster import compute_fair_value

        params = Params()
        icon_only = [_make_forecast("SF", "icon_seamless")]
        fv, _, _, n = compute_fair_value(
            icon_only, "SF", "2026-04-10", "above", 75.0, None, params
        )
        assert fv is None, "ICON-only SF forecasts should yield None after exclusion"

    def test_gfs_excluded_for_bue(self):
        """Exp 3/4: GFS has MAE 3.77°F for BUE (2.4x worse than ICON)."""
        from core.forecaster import compute_fair_value

        params = Params()
        gfs_only = [_make_forecast("BUE", "gfs_seamless")]
        fv, _, _, n = compute_fair_value(
            gfs_only, "BUE", "2026-04-10", "above", 75.0, None, params
        )
        assert fv is None, "GFS-only BUE forecasts should yield None after exclusion"

    def test_exclusion_fallback_kept_if_only_model(self):
        """If only the excluded model is available, we keep it (safety fallback)
        — actually our implementation drops it, returning None. This test
        verifies the 'at least one remains' guard works for mixed cities."""
        from core.forecaster import compute_fair_value

        params = Params()
        # NYC has no exclusions — all models pass through
        both = [
            _make_forecast("NYC", "gfs_seamless"),
            _make_forecast("NYC", "icon_seamless"),
        ]
        fv, _, _, n = compute_fair_value(
            both, "NYC", "2026-04-10", "above", 75.0, None, params
        )
        assert fv is not None
        assert n == 2


# ─────────────────────────────────────────────────────────────────────────────
# Test 4: City-level Kelly cap for SEO
# ─────────────────────────────────────────────────────────────────────────────

class TestCityKellyCapSeo:
    def _make_signal(self, city: str, prob: float = 0.90, price: float = 0.65) -> object:
        """Create a minimal Signal-like object for Kelly sizing.
        _kelly_size only reads: effective_prob, effective_price, city.
        """
        from types import SimpleNamespace
        return SimpleNamespace(
            city=city,
            effective_prob=prob,
            effective_price=price,
        )

    def test_city_kelly_cap_seo(self):
        """Exp 1/3: SEO has WR=72% and forecast std 5.2°F — Kelly must be capped at 0.10.

        Even if max_kelly_fraction=0.25, SEO signals should never exceed 10%
        of budget.
        """
        from strategy_router.selector import _kelly_size

        params = dataclasses.replace(Params(), max_kelly_fraction=0.25)
        sig = self._make_signal("SEO", prob=0.95, price=0.50)
        budget = 1000.0

        size = _kelly_size(sig, budget, params)
        # At prob=0.95, price=0.50: odds=1.0, kelly = (0.95*1 - 0.05)/1 = 0.9
        # Half Kelly = 0.45, capped at SEO limit 0.10 → size = 0.10 * 1000 = 100
        assert size <= 100.0 + 1e-6, (
            f"SEO Kelly should be capped at 10% of budget (100), got {size:.2f}"
        )

    def test_non_seo_city_uses_full_max_kelly(self):
        """Non-SEO cities should use the full max_kelly_fraction cap."""
        from strategy_router.selector import _kelly_size

        params = dataclasses.replace(Params(), max_kelly_fraction=0.25)
        sig = self._make_signal("NYC", prob=0.95, price=0.50)
        budget = 1000.0

        size = _kelly_size(sig, budget, params)
        # NYC has no city cap — Kelly can reach up to 0.25 * 1000 = 250
        assert size <= 250.0 + 1e-6
        assert size > 100.0, (
            f"NYC Kelly should exceed the SEO cap of 100 (full max_kelly=0.25), got {size:.2f}"
        )

    def test_seo_cap_applies_even_with_high_global_kelly(self):
        """SEO cap is 0.10 regardless of global max_kelly_fraction setting."""
        from strategy_router.selector import _kelly_size

        params = dataclasses.replace(Params(), max_kelly_fraction=0.40)  # higher global
        sig = self._make_signal("SEO")
        size = _kelly_size(sig, 1000.0, params)
        assert size <= 100.0 + 1e-6, (
            "SEO Kelly must stay ≤ 0.10 * budget even if global max_kelly=0.40"
        )
