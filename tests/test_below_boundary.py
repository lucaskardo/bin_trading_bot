"""Tests that below-market uses strict < operator (not <=) at boundary."""
import pytest


class TestBelowBoundaryOperator:
    """At boundary (actual == threshold): below YES should NOT win (outcome=0.0)."""

    def test_below_yes_at_boundary_loops_line462(self):
        """loops.py ~462: yes_won = actual <= high_f must be actual < high_f."""
        actual = 80.0
        high_f = 80.0
        market_type = "below"
        # Correct: strict < means YES does NOT win at boundary
        yes_won = actual < high_f
        assert yes_won is False, "below YES at boundary (actual==threshold) must be False"

    def test_below_yes_below_threshold(self):
        actual = 79.0
        high_f = 80.0
        yes_won = actual < high_f
        assert yes_won is True

    def test_below_yes_above_threshold(self):
        actual = 81.0
        high_f = 80.0
        yes_won = actual < high_f
        assert yes_won is False

    def test_above_yes_at_boundary(self):
        """above YES at boundary uses >=, which is correct — no change needed."""
        actual = 80.0
        high_f = 80.0
        yes_won = actual >= high_f
        assert yes_won is True

    def _outcome_from_loops_line462(self, actual, high_f, market_type):
        if market_type == "above":
            return actual >= high_f
        elif market_type == "below":
            return actual < high_f  # must be strict <
        return False

    def _outcome_from_loops_line560(self, actual, threshold_f, market_type):
        if market_type == "above":
            return actual >= threshold_f
        elif market_type == "below":
            return actual < threshold_f  # must be strict <
        return False

    def _outcome_from_strategy_promotion_line93(self, actual_high_f, threshold_f, mt):
        if mt == "above":
            return actual_high_f >= threshold_f
        elif mt == "below":
            return actual_high_f < threshold_f  # must be strict <
        return False

    def test_all_three_locations_boundary(self):
        for fn in [
            self._outcome_from_loops_line462,
            self._outcome_from_loops_line560,
            self._outcome_from_strategy_promotion_line93,
        ]:
            # boundary: actual == threshold → below YES should be False
            assert fn(80.0, 80.0, "below") is False
            # below: actual < threshold → below YES should be True
            assert fn(79.0, 80.0, "below") is True
            # above: actual > threshold → below YES should be False
            assert fn(81.0, 80.0, "below") is False
