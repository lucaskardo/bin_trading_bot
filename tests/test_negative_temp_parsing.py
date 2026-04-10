"""Tests for negative temperature parsing in polymarket_client."""
import re
import pytest


# We'll import the regexes and _c_to_f from the module
from clients.polymarket_client import (
    _ABOVE_RE,
    _BELOW_RE,
    _BAND_RE,
    _PM_OR_HIGHER,
    _PM_OR_LOWER,
    _PM_RANGE,
    _c_to_f,
)


class TestNegativeTempParsing:
    def _parse_above(self, text):
        m = _ABOVE_RE.search(text)
        return float(m.group(1)) if m else None

    def _parse_below(self, text):
        m = _BELOW_RE.search(text)
        return float(m.group(1)) if m else None

    def _parse_pm_higher(self, text):
        m = _PM_OR_HIGHER.search(text)
        return float(m.group(1)) if m else None

    def _parse_pm_lower(self, text):
        m = _PM_OR_LOWER.search(text)
        return float(m.group(1)) if m else None

    # --- Negative temperatures ---

    def test_above_negative_f(self):
        result = self._parse_above("above -5°F")
        assert result == -5.0, f"Expected -5.0, got {result}"

    def test_below_negative_f(self):
        result = self._parse_below("below -10°F")
        assert result == -10.0, f"Expected -10.0, got {result}"

    def test_above_negative_c(self):
        result = self._parse_above("above -5°C")
        assert result == -5.0, f"Expected -5.0, got {result}"

    def test_below_negative_c(self):
        result = self._parse_below("below -15°C")
        assert result == -15.0, f"Expected -15.0, got {result}"

    def test_pm_or_higher_negative(self):
        result = self._parse_pm_higher("-5°F or higher")
        assert result == -5.0, f"Expected -5.0, got {result}"

    def test_pm_or_lower_negative(self):
        result = self._parse_pm_lower("-10°F or lower")
        assert result == -10.0, f"Expected -10.0, got {result}"

    # --- "at least" / "minimum" phrases ---

    def test_at_least_parsed_as_above(self):
        result = self._parse_above("at least 68°F")
        assert result == 68.0, f"Expected 68.0, got {result}"

    def test_minimum_parsed_as_above(self):
        result = self._parse_above("minimum 65°F")
        assert result == 65.0, f"Expected 65.0, got {result}"

    def test_at_most_parsed_as_below(self):
        result = self._parse_below("at most 72°F")
        assert result == 72.0, f"Expected 72.0, got {result}"

    def test_maximum_parsed_as_below(self):
        result = self._parse_below("maximum 80°F")
        assert result == 80.0, f"Expected 80.0, got {result}"

    # --- Positive values unchanged ---

    def test_above_positive_unchanged(self):
        assert self._parse_above("above 75°F") == 75.0

    def test_below_positive_unchanged(self):
        assert self._parse_below("below 68°F") == 68.0

    def test_pm_or_higher_positive(self):
        assert self._parse_pm_higher("56°F or higher") == 56.0

    def test_pm_or_lower_positive(self):
        assert self._parse_pm_lower("50°F or lower") == 50.0
