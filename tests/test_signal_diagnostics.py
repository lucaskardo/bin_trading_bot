"""Tests for Phase 1: Signal rejection diagnostics.

Verifies that generate_signals() populates last_rejection_counts
with a counter for each filter that fired.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from strategies.value_entry import ValueEntryStrategy
from shared.params import PARAMS


def _make_market(**overrides):
    base = {
        "ticker": "TEST-CITY-HIGH-2026-04-10T",
        "city": "NYC",
        "target_date": "2026-04-10",
        "high_f": 72.0,
        "market_price": 0.50,
        "open_interest": 50,
        "bid": 0.48,
        "ask": 0.52,
        "exchange": "polymarket",
        "orderbook": {"bids": [{"price": 0.48, "size": 500}], "asks": [{"price": 0.52, "size": 500}]},
    }
    base.update(overrides)
    return base


def _make_forecast(city="NYC", target_date="2026-04-10", high_f=72.0):
    from shared.types import ModelForecast
    return ModelForecast(
        model_name="GFS",
        city=city,
        target_date=target_date,
        predicted_high_f=high_f,
        publish_time="2026-04-09T12:00:00",
    )


class TestRejectionCounts:

    def _make_strategy(self):
        return ValueEntryStrategy()

    def test_rejection_counts_attribute_exists(self):
        """ValueEntryStrategy must have last_rejection_counts attribute after init."""
        strategy = self._make_strategy()
        assert hasattr(strategy, "last_rejection_counts"), (
            "ValueEntryStrategy must have last_rejection_counts attribute"
        )

    def test_low_open_interest_counted(self):
        """Market with open_interest below min_open_interest increments low_open_interest counter."""
        from dataclasses import replace
        params = replace(PARAMS, min_open_interest=20)
        strategy = self._make_strategy()

        market = _make_market(open_interest=5)
        forecast = _make_forecast()

        with patch("strategies.value_entry.compute_fair_value") as mock_fv:
            mock_fv.return_value = (0.65, 72.0, 3.0, 4)
            strategy.generate_signals([market], [forecast], params=params)

        counts = strategy.last_rejection_counts
        assert counts.get("low_open_interest", 0) >= 1, (
            f"Expected low_open_interest >= 1, got {counts}"
        )

    def test_wide_spread_counted(self):
        """Market with spread > 0.15 increments wide_spread counter."""
        strategy = self._make_strategy()
        market = _make_market(spread=0.25)  # spread explicitly set > 0.15
        forecast = _make_forecast()

        with patch("strategies.value_entry.compute_fair_value") as mock_fv:
            mock_fv.return_value = (0.65, 72.0, 3.0, 4)
            strategy.generate_signals([market], [forecast], params=PARAMS)

        counts = strategy.last_rejection_counts
        assert counts.get("wide_spread", 0) >= 1, (
            f"Expected wide_spread >= 1, got {counts}"
        )

    def test_no_fields_counted(self):
        """Market missing ticker increments no_fields counter."""
        strategy = self._make_strategy()
        market = _make_market(ticker=None)
        forecast = _make_forecast()

        strategy.generate_signals([market], [forecast], params=PARAMS)

        counts = strategy.last_rejection_counts
        assert counts.get("no_fields", 0) >= 1, (
            f"Expected no_fields >= 1, got {counts}"
        )

    def test_not_core_city_counted(self):
        """Market for a non-core city increments not_core_city counter."""
        strategy = self._make_strategy()
        market = _make_market(city="TIMBUKTU", ticker="TEST-TIMBUKTU-HIGH-2026-04-10T")
        forecast = _make_forecast(city="TIMBUKTU")

        strategy.generate_signals([market], [forecast], params=PARAMS)

        counts = strategy.last_rejection_counts
        assert counts.get("not_core_city", 0) >= 1, (
            f"Expected not_core_city >= 1, got {counts}"
        )

    def test_rejection_summary_printed_to_stderr(self, capsys):
        """generate_signals() must print Rejections: summary to stderr."""
        strategy = self._make_strategy()
        market = _make_market(open_interest=1)
        forecast = _make_forecast()

        with patch("strategies.value_entry.compute_fair_value") as mock_fv:
            mock_fv.return_value = (0.65, 72.0, 3.0, 4)
            strategy.generate_signals([market], [forecast], params=PARAMS)

        captured = capsys.readouterr()
        assert "Rejections:" in captured.err, (
            f"Expected 'Rejections:' in stderr, got: {captured.err!r}"
        )

    def test_last_rejection_counts_reset_each_call(self):
        """last_rejection_counts reflects only the most recent generate_signals() call."""
        strategy = self._make_strategy()

        # First call: market with low OI
        market1 = _make_market(open_interest=1)
        with patch("strategies.value_entry.compute_fair_value", return_value=(0.65, 72.0, 3.0, 4)):
            strategy.generate_signals([market1], [_make_forecast()], params=PARAMS)

        first_counts = dict(strategy.last_rejection_counts)

        # Second call: no markets at all
        strategy.generate_signals([], [], params=PARAMS)

        second_counts = strategy.last_rejection_counts
        assert second_counts == {}, (
            f"Counts should be empty when no markets passed, got {second_counts}"
        )
        # And first_counts should have had something
        assert sum(first_counts.values()) >= 1
