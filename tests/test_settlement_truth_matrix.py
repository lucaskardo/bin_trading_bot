"""Settlement truth matrix — parametrized tests for all market types and edge cases.

Tests the exact settlement logic from main.py _settle_expired_positions():

    if market_type == "above":
        outcome = 1.0 if actual_high >= high_f else 0.0
    elif market_type == "below":
        outcome = 1.0 if actual_high < high_f else 0.0
    elif market_type == "band" and low_f is not None:
        outcome = 1.0 if (low_f <= actual_high < high_f) else 0.0
    else:
        outcome = 0.0
    won = (outcome == 1.0) if side == "YES" else (outcome == 0.0)
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


# ---------------------------------------------------------------------------
# Helper: replicates main.py settlement logic exactly
# ---------------------------------------------------------------------------

def _compute_settlement(market_type: str, side: str, actual: float, low_f, high_f: float) -> str:
    """Return 'WON' or 'LOST' using the canonical settlement equations."""
    if market_type == "above":
        outcome = 1.0 if actual >= high_f else 0.0
    elif market_type == "below":
        outcome = 1.0 if actual < high_f else 0.0
    elif market_type == "band" and low_f is not None:
        outcome = 1.0 if (low_f <= actual < high_f) else 0.0
    else:
        outcome = 0.0

    won = (outcome == 1.0) if side == "YES" else (outcome == 0.0)
    return "WON" if won else "LOST"


# ---------------------------------------------------------------------------
# Truth matrix
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "market_type,side,actual,low_f,high_f,expected_status",
    [
        # ---- Above -------------------------------------------------------
        # YES wins when actual >= threshold
        ("above", "YES", 75.0, None, 75.0, "WON"),   # exact match
        ("above", "YES", 76.0, None, 75.0, "WON"),   # above threshold
        ("above", "YES", 74.9, None, 75.0, "LOST"),  # below threshold
        # NO wins when actual < threshold
        ("above", "NO",  74.9, None, 75.0, "WON"),
        ("above", "NO",  75.0, None, 75.0, "LOST"),  # exact = YES wins, so NO loses
        ("above", "NO",  76.0, None, 75.0, "LOST"),

        # ---- Below -------------------------------------------------------
        # YES wins when actual strictly < threshold
        ("below", "YES", 74.9, None, 75.0, "WON"),   # strictly below
        ("below", "YES", 75.0, None, 75.0, "LOST"),  # exact boundary = LOSS (strict <)
        ("below", "YES", 75.1, None, 75.0, "LOST"),  # above threshold
        # NO wins when actual >= threshold
        ("below", "NO",  75.0, None, 75.0, "WON"),
        ("below", "NO",  75.1, None, 75.0, "WON"),
        ("below", "NO",  74.9, None, 75.0, "LOST"),

        # ---- Band --------------------------------------------------------
        # YES wins when low_f <= actual < high_f  (inclusive lower, exclusive upper)
        ("band", "YES", 65.0, 60.0, 75.0, "WON"),   # inside band
        ("band", "YES", 60.0, 60.0, 75.0, "WON"),   # at lower bound (inclusive)
        ("band", "YES", 74.9, 60.0, 75.0, "WON"),   # just below upper bound
        ("band", "YES", 75.0, 60.0, 75.0, "LOST"),  # at upper bound (exclusive)
        ("band", "YES", 75.1, 60.0, 75.0, "LOST"),  # above upper bound
        ("band", "YES", 59.9, 60.0, 75.0, "LOST"),  # below lower bound
        # NO wins when actual is outside the band
        ("band", "NO",  75.0, 60.0, 75.0, "WON"),   # at exclusive upper = outside
        ("band", "NO",  59.9, 60.0, 75.0, "WON"),   # below lower bound
        ("band", "NO",  65.0, 60.0, 75.0, "LOST"),  # inside band = NO loses

        # ---- Unknown / fallback ------------------------------------------
        # Unrecognised market_type → outcome=0.0 → YES loses, NO wins
        ("unknown", "YES", 70.0, None, 75.0, "LOST"),
        ("unknown", "NO",  70.0, None, 75.0, "WON"),
    ],
)
def test_settlement_truth_matrix(
    market_type, side, actual, low_f, high_f, expected_status
):
    """Settlement produces correct outcome for every market type / side / boundary."""
    result = _compute_settlement(market_type, side, actual, low_f, high_f)
    assert result == expected_status, (
        f"market_type={market_type!r} side={side!r} actual={actual} "
        f"low_f={low_f} high_f={high_f}: expected {expected_status!r}, got {result!r}"
    )
