"""
TDD tests for Phase 1: complete paper overrides + parameterize city MAE penalty.

Test 1: PAPER_PARAMS_OVERRIDES contains bracket_distance_min_f key
Test 2: PAPER_PARAMS_OVERRIDES contains min_executable_edge key
Test 3: Params has city_mae_penalty_scale attribute (default 1.0)
Test 4: With city_mae_penalty_scale=0.0, cities get NO edge penalty
Test 5: With default Params (live mode), city MAE penalty is unchanged
"""

from __future__ import annotations

import pytest

from shared.params import Params


def _get_paper_overrides() -> dict:
    """Import main inside function to avoid module-level load_dotenv() side effects."""
    import main as _main
    return _main.PAPER_PARAMS_OVERRIDES


# ─────────────────────────────────────────────────────────────────────────────
# Test 1 & 2: PAPER_PARAMS_OVERRIDES completeness
# ─────────────────────────────────────────────────────────────────────────────

class TestPaperParamsOverridesCompleteness:
    def test_contains_bracket_distance_min_f(self):
        overrides = _get_paper_overrides()
        assert "bracket_distance_min_f" in overrides, (
            "bracket_distance_min_f is the 3rd biggest blocker (20 rejections) — must be in overrides"
        )

    def test_bracket_distance_min_f_value_is_validated_exp2(self):
        """Autoresearch sweet spot: bracket=2.5 balances trade volume vs quality.
        2.5 → Sharpe 19.7, WR 85%; 3.0 → higher Sharpe but fewer trades.
        For paper mode, 2.5 generates more settlement data while maintaining quality."""
        val = _get_paper_overrides()["bracket_distance_min_f"]
        assert val == 2.5, (
            f"bracket_distance_min_f should be 2.5 (autoresearch sweet spot), got {val}"
        )

    def test_contains_min_executable_edge(self):
        overrides = _get_paper_overrides()
        assert "min_executable_edge" in overrides, (
            "min_executable_edge is the 2nd biggest blocker (55 rejections) — must be in overrides"
        )

    def test_min_executable_edge_value_is_set(self):
        """Paper mode must have min_executable_edge set (quality-over-quantity approach)."""
        val = _get_paper_overrides()["min_executable_edge"]
        assert val is not None, "min_executable_edge must be set in PAPER_PARAMS_OVERRIDES"
        assert 0.0 < val <= 0.15, f"paper min_executable_edge={val} out of reasonable range [0, 0.15]"

    def test_contains_max_cluster_exposure_pct(self):
        assert "max_cluster_exposure_pct" in _get_paper_overrides()

    def test_contains_max_city_exposure_pct(self):
        assert "max_city_exposure_pct" in _get_paper_overrides()

    def test_contains_city_mae_penalty_scale(self):
        assert "city_mae_penalty_scale" in _get_paper_overrides()

    def test_stale_forecast_hours_is_24_or_more(self):
        """stale_forecast_hours must be >= 24 in paper mode.

        Default is 6h — same as the forecast cache TTL.  When both are 6h,
        every position gets force-closed as 'stale_forecast' before any real
        exit rule (reversal, convergence, max_hold_time) gets a chance to
        evaluate it, bleeding money on forced exits.
        """
        overrides = _get_paper_overrides()
        assert "stale_forecast_hours" in overrides, (
            "stale_forecast_hours must be overridden in paper mode to avoid "
            "killing every position the moment the 6h forecast cache expires"
        )
        val = overrides["stale_forecast_hours"]
        assert val >= 24.0, (
            f"paper stale_forecast_hours={val} must be >= 24 so real exit "
            "rules fire before the stale-forecast safety net"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Test 3: Params has city_mae_penalty_scale and city_mae_penalty_default
# ─────────────────────────────────────────────────────────────────────────────

class TestParamsCityMaePenalty:
    def test_city_mae_penalty_scale_exists_with_default_1(self):
        p = Params()
        assert hasattr(p, "city_mae_penalty_scale"), "Params must have city_mae_penalty_scale"
        assert p.city_mae_penalty_scale == 1.0, (
            f"Default city_mae_penalty_scale should be 1.0, got {p.city_mae_penalty_scale}"
        )

    def test_city_mae_penalty_default_exists(self):
        p = Params()
        assert hasattr(p, "city_mae_penalty_default"), "Params must have city_mae_penalty_default"
        assert p.city_mae_penalty_default == 0.02, (
            f"Default city_mae_penalty_default should be 0.02, got {p.city_mae_penalty_default}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Test 4: With scale=0.0, cities get NO penalty
# ─────────────────────────────────────────────────────────────────────────────

class TestCityMaePenaltyScaling:
    def _get_min_edge_for_city(self, city: str, params: Params) -> float:
        """Call generate_signals in a controlled way and capture the min_edge threshold."""
        from strategies.value_entry import ValueEntryStrategy
        import dataclasses

        strategy = ValueEntryStrategy(params=params)
        # Access the internal threshold computation directly
        # by calling the private method that computes min_edge
        # We test indirectly: NYC penalty=0, TYO penalty=0.03 at scale=1.0
        # At scale=0.0, both should have same effective penalty
        return strategy._city_mae_penalty(city)

    def test_scale_zero_gives_zero_penalty(self):
        """With scale=0.0, all cities should have zero MAE penalty."""
        import dataclasses
        p = dataclasses.replace(Params(), city_mae_penalty_scale=0.0)
        from strategies.value_entry import ValueEntryStrategy
        strategy = ValueEntryStrategy(params=p)
        # TYO normally has 0.03 penalty — at scale=0.0 it should be 0
        penalty = strategy._city_mae_penalty("TYO")
        assert penalty == 0.0, f"At scale=0.0, TYO penalty should be 0.0, got {penalty}"

    def test_scale_one_preserves_original_penalty(self):
        """With scale=1.0 (default), penalty is unchanged from original values."""
        p = Params()  # default scale=1.0
        from strategies.value_entry import ValueEntryStrategy
        strategy = ValueEntryStrategy(params=p)
        # NYC has 0.0 in _CITY_MAE_PENALTY — should stay 0.0
        assert strategy._city_mae_penalty("NYC") == 0.0
        # TYO has 0.03 — should stay 0.03 (IST/ANK removed from CORE_CITIES)
        assert abs(strategy._city_mae_penalty("TYO") - 0.03) < 1e-9

    def test_unknown_city_uses_penalty_default(self):
        """Unknown city should use city_mae_penalty_default * scale."""
        import dataclasses
        p = dataclasses.replace(Params(), city_mae_penalty_default=0.02, city_mae_penalty_scale=0.5)
        from strategies.value_entry import ValueEntryStrategy
        strategy = ValueEntryStrategy(params=p)
        penalty = strategy._city_mae_penalty("XYZ")
        assert abs(penalty - 0.01) < 1e-9, f"Unknown city penalty should be 0.02*0.5=0.01, got {penalty}"

    def test_live_default_params_unchanged(self):
        """Default Params() (live mode) penalty should be exactly the same as before."""
        p = Params()  # default city_mae_penalty_scale=1.0
        from strategies.value_entry import ValueEntryStrategy
        strategy = ValueEntryStrategy(params=p)
        # Test several cities from the original _CITY_MAE_PENALTY dict
        assert strategy._city_mae_penalty("NYC") == 0.0
        assert strategy._city_mae_penalty("CHI") == pytest.approx(0.01)
        assert strategy._city_mae_penalty("SEA") == pytest.approx(0.02)
        assert strategy._city_mae_penalty("TYO") == pytest.approx(0.03)
        # Unknown city uses default
        assert strategy._city_mae_penalty("UNKNOWN") == pytest.approx(0.02)


# ─────────────────────────────────────────────────────────────────────────────
# Test: autoresearch search space includes new params
# ─────────────────────────────────────────────────────────────────────────────

class TestAutoresearchSearchSpace:
    def test_search_space_has_city_mae_penalty_default(self):
        from research.autoresearch import _SEARCH_SPACE
        assert "city_mae_penalty_default" in _SEARCH_SPACE

    def test_search_space_has_city_mae_penalty_scale(self):
        from research.autoresearch import _SEARCH_SPACE
        assert "city_mae_penalty_scale" in _SEARCH_SPACE

    def test_search_space_size_at_least_17(self):
        # stale_forecast_hours removed (operational, not strategic) — floor lowered to 17
        from research.autoresearch import _SEARCH_SPACE
        assert len(_SEARCH_SPACE) >= 17, (
            f"Search space should have >= 17 params, got {len(_SEARCH_SPACE)}"
        )
