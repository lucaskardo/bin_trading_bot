from __future__ import annotations

from opportunity.types import Opportunity, convert_to_signal


def _opp(side="YES", sf=None):
    return Opportunity(
        source="revision_momentum",
        market_id="m1",
        ticker="t1",
        city="AUS",
        target_date="2026-04-10",
        market_type="above",
        high_f=70.0,
        low_f=None,
        side=side,
        market_price=0.10 if side == "YES" else 0.90,
        predicted_fair_value=0.22 if side == "YES" else 0.08,
        predicted_edge=0.12,
        confidence=0.9,
        supporting_features=sf or {
            "revision_confirmed": True,
            "revision_delta_f": 1.25,
            "velocity": 1.25,
            "persistence": 2,
        },
    )


def test_convert_to_signal_preserves_sidecar_metadata_yes():
    sig = convert_to_signal(_opp("YES"))
    assert sig.strategy_name == "revision_momentum"
    assert sig.revision_confirmed is True
    assert sig.revision_delta_f == 1.25
    assert sig.supporting_features["revision_confirmed"] is True
    assert sig.supporting_features["revision_delta_f"] == 1.25
    assert sig.executable_price == 0.10


def test_convert_to_signal_preserves_sidecar_metadata_no():
    sig = convert_to_signal(_opp("NO"))
    assert sig.strategy_name == "revision_momentum"
    assert sig.revision_confirmed is True
    assert sig.revision_delta_f == 1.25
    assert sig.supporting_features["velocity"] == 1.25
    assert abs(sig.executable_price - 0.10) < 1e-9  # NO price = 1 - YES market price
