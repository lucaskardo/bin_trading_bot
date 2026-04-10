"""Tests for compute_forecast_confidence and its integration into position sizing."""
import pytest
from core.forecaster import compute_forecast_confidence


class TestComputeForecastConfidence:
    def test_tail_contract_gets_tiny_position(self):
        """Extreme z-score (>3) → near-zero confidence."""
        confidence = compute_forecast_confidence(75.0, 95.0, 5.0, 3, 24, "NYC")
        assert confidence < 0.15, f"Extreme tail should have low confidence, got {confidence}"

    def test_near_consensus_gets_full_position(self):
        """Threshold close to consensus with 3 models → high confidence."""
        confidence = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 12, "NYC")
        assert confidence > 0.70, f"Near consensus should have high confidence, got {confidence}"

    def test_single_model_reduces_confidence(self):
        """Fewer models → less confidence."""
        c3 = compute_forecast_confidence(75.0, 78.0, 5.0, 3, 24, "NYC")
        c1 = compute_forecast_confidence(75.0, 78.0, 5.0, 1, 24, "NYC")
        assert c1 < c3, "Single model should have lower confidence than three"

    def test_long_lead_reduces_confidence(self):
        """Longer lead time → less confidence."""
        c_short = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 12, "NYC")
        c_long = compute_forecast_confidence(75.0, 77.0, 5.0, 3, 96, "NYC")
        assert c_long < c_short, "Long lead should have lower confidence than short"

    def test_z_score_thresholds(self):
        """z-score bands apply correct multipliers."""
        # z=1.5 → multiplier 0.50 (assuming 3 models, short lead)
        c_15 = compute_forecast_confidence(75.0, 82.5, 5.0, 3, 12, "NYC")  # dist=7.5, z=1.5
        c_10 = compute_forecast_confidence(75.0, 80.0, 5.0, 3, 12, "NYC")  # dist=5.0, z=1.0
        assert c_10 > c_15, "z=1.0 should have higher confidence than z=1.5"

    def test_output_clamped_to_01(self):
        """Output is always in [0.01, 1.0]."""
        for consensus in [60.0, 75.0, 90.0]:
            for threshold in [50.0, 75.0, 120.0]:
                for n in [1, 3, 10]:
                    c = compute_forecast_confidence(consensus, threshold, 5.0, n, 48, "NYC")
                    assert 0.01 <= c <= 1.0, f"confidence={c} out of [0.01, 1.0]"

    def test_zero_models_handled_gracefully(self):
        """n_models=0 should not crash, and give low confidence."""
        c = compute_forecast_confidence(75.0, 77.0, 5.0, 0, 24, "NYC")
        assert c <= 0.01, f"0 models should give minimum confidence, got {c}"

    def test_very_small_std_handled(self):
        """std_f=0 should not cause division by zero."""
        c = compute_forecast_confidence(75.0, 77.0, 0.0, 3, 24, "NYC")
        assert 0.01 <= c <= 1.0


class TestConfidenceInSelector:
    """Integration: confidence scales Kelly size in selector."""

    def test_low_confidence_reduces_size(self):
        """Signal with confidence=0.1 should get ~10% of a confidence=1.0 signal's size."""
        from strategies.base import Signal
        from strategy_router.selector import select_signals
        from shared.params import PARAMS

        def _make_sig(confidence: float) -> Signal:
            return Signal(
                strategy_name="value_entry",
                market_id="TEST",
                ticker="TEST",
                source="kalshi",
                city="NYC",
                target_date="2026-06-01",
                market_type="above",
                high_f=85.0,
                market_price=0.40,
                fair_value=0.60,
                executable_price=0.42,
                edge=0.20,
                executable_edge=0.18,
                side="YES",
                confidence=confidence,
                effective_prob=0.60,
                effective_price=0.42,
                effective_edge=0.18,
            )

        sig_high = _make_sig(1.0)
        sig_low = _make_sig(0.1)

        from dataclasses import replace as _replace
        params = _replace(PARAMS)

        orders_high = select_signals([sig_high], {"value_entry": 1000.0}, [], 10000.0, params)
        orders_low = select_signals([sig_low], {"value_entry": 1000.0}, [], 10000.0, params)

        size_high = next((o["size_usd"] for o in orders_high if o.get("size_usd", 0) > 0), 0)
        size_low = next((o["size_usd"] for o in orders_low if o.get("size_usd", 0) > 0), 0)

        assert size_high > 0, "High-confidence signal should have positive size"
        assert size_low > 0, "Low-confidence signal should have positive size"
        assert size_low < size_high * 0.5, (
            f"Low-confidence size ({size_low}) should be much less than high-confidence ({size_high})"
        )
