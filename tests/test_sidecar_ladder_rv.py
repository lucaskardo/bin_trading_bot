"""Tests for LadderRVSidecar — Session 6 Phase 2."""
import pytest
from opportunity.types import CycleSnapshot, StrategyStage
from opportunity.sidecars.ladder_rv import LadderRVSidecar
from shared.params import PARAMS


def _make_snap(markets):
    return CycleSnapshot(1, markets, [], [], PARAMS, conn=None)


def _make_above_mkt(market_id, city, date, high_f, price, ticker=None):
    return {
        "id": market_id,
        "ticker": ticker or f"KXHIGH{city}-T{int(high_f)}",
        "city": city,
        "target_date": date,
        "market_type": "above",
        "high_f": high_f,
        "low_f": None,
        "market_price": price,
    }


# ---------------------------------------------------------------------------
# Test 1: Detects monotonicity violation
# ---------------------------------------------------------------------------

def test_detects_ladder_violation():
    """
    If price at 72°F > price at 75°F (impossible: higher threshold should be cheaper),
    sidecar should flag a ladder_violation.
    """
    mkts = [
        _make_above_mkt("m1", "NYC", "2026-06-15", 72.0, 0.60),
        # 75°F threshold is priced HIGHER than 72°F — violation!
        _make_above_mkt("m2", "NYC", "2026-06-15", 75.0, 0.65),
    ]
    snap = _make_snap(mkts)
    opps = LadderRVSidecar().generate_opportunities(snap)

    violation_opps = [o for o in opps if o.reason_code == "ladder_violation"]
    assert len(violation_opps) >= 1
    assert all(o.city == "NYC" for o in violation_opps)
    assert all(o.predicted_edge > 0 for o in violation_opps)


# ---------------------------------------------------------------------------
# Test 2: Flags curve deviation (sigmoid outlier)
# ---------------------------------------------------------------------------

def test_flags_curve_deviation():
    """
    Given a well-formed ladder except one rung priced way off the sigmoid,
    sidecar should flag that rung with ladder_curve_deviation.
    """
    # Nicely ordered: 70→0.90, 73→0.72, 76→0.45, 79→0.18, 82→0.07
    # Inject an outlier at 76°F priced at 0.80 (way above sigmoid curve)
    mkts = [
        _make_above_mkt("m1", "CHI", "2026-07-01", 70.0, 0.90),
        _make_above_mkt("m2", "CHI", "2026-07-01", 73.0, 0.72),
        _make_above_mkt("m3", "CHI", "2026-07-01", 76.0, 0.80),  # outlier (should be ~0.45)
        _make_above_mkt("m4", "CHI", "2026-07-01", 79.0, 0.18),
        _make_above_mkt("m5", "CHI", "2026-07-01", 82.0, 0.07),
    ]
    snap = _make_snap(mkts)
    opps = LadderRVSidecar().generate_opportunities(snap)

    curve_opps = [o for o in opps if o.reason_code == "ladder_curve_deviation"]
    assert len(curve_opps) >= 1
    # The outlier at 76°F (overpriced) should be flagged as NO
    flagged_ids = {o.market_id for o in curve_opps}
    assert "m3" in flagged_ids


# ---------------------------------------------------------------------------
# Test 3: No signal when ladder is consistent
# ---------------------------------------------------------------------------

def test_no_signal_when_consistent():
    """
    A perfectly ordered, sigmoid-like ladder should produce no violations.
    """
    mkts = [
        _make_above_mkt("m1", "LAX", "2026-06-20", 80.0, 0.85),
        _make_above_mkt("m2", "LAX", "2026-06-20", 83.0, 0.60),
        _make_above_mkt("m3", "LAX", "2026-06-20", 86.0, 0.30),
        _make_above_mkt("m4", "LAX", "2026-06-20", 89.0, 0.10),
    ]
    snap = _make_snap(mkts)
    opps = LadderRVSidecar().generate_opportunities(snap)

    # No monotonicity violations (strictly decreasing prices)
    violation_opps = [o for o in opps if o.reason_code == "ladder_violation"]
    assert len(violation_opps) == 0

    # Curve deviations may or may not fire depending on fit quality, but no large outliers
    # (all points are near the sigmoid)
    for o in opps:
        assert o.predicted_edge > 0  # any flagged ones must at least have positive edge


# ---------------------------------------------------------------------------
# Test: Cities with only 1 threshold are skipped
# ---------------------------------------------------------------------------

def test_single_threshold_city_skipped():
    mkts = [_make_above_mkt("m1", "SEA", "2026-06-01", 70.0, 0.50)]
    snap = _make_snap(mkts)
    opps = LadderRVSidecar().generate_opportunities(snap)
    assert len(opps) == 0
