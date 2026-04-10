"""Tests for opportunity/types.py — Phase 1."""
import pytest

from opportunity.types import (
    Opportunity, StrategyStage, CycleSnapshot, convert_to_signal,
    OpportunitySidecar,
)
from strategies.base import Signal


# ---------------------------------------------------------------------------
# Test 1: Opportunity dataclass construction and defaults
# ---------------------------------------------------------------------------

def test_opportunity_dataclass_defaults():
    opp = Opportunity(
        source="tail_edge",
        market_id="mkt-001",
        ticker="KXHIGHNY-2026-01-01-T72",
        city="NYC",
        target_date="2026-01-01",
    )
    assert opp.source == "tail_edge"
    assert opp.market_type == "above"
    assert opp.side == "YES"
    assert opp.market_price == 0.5
    assert opp.predicted_fair_value == 0.5
    assert opp.predicted_edge == 0.0
    assert opp.epistemic_uncertainty == 0.0
    assert opp.aleatoric_uncertainty == 0.0
    assert opp.policy_decision == "PENDING"
    assert opp.fair_value_core is None
    assert opp.approved_size_usd is None
    assert opp.supporting_features == {}
    assert opp.created_at != ""


def test_opportunity_custom_fields():
    opp = Opportunity(
        source="ladder_rv",
        market_id="mkt-002",
        ticker="KXHIGHCHI-2026-01-02-T75",
        city="CHI",
        target_date="2026-01-02",
        high_f=75.0,
        side="NO",
        market_price=0.7,
        predicted_fair_value=0.55,
        predicted_edge=0.15,
        confidence=0.8,
        epistemic_uncertainty=0.1,
        reason_code="ladder_violation",
        supporting_features={"residual": 0.12},
        policy_decision="PAPER_NORMAL",
        tier=1,
        approved_size_usd=50.0,
    )
    assert opp.side == "NO"
    assert opp.predicted_edge == 0.15
    assert opp.tier == 1
    assert opp.approved_size_usd == 50.0
    assert opp.supporting_features["residual"] == 0.12


# ---------------------------------------------------------------------------
# Test 2: StrategyStage enum values
# ---------------------------------------------------------------------------

def test_strategy_stage_enum():
    assert StrategyStage.SHADOW == "SHADOW"
    assert StrategyStage.PAPER_SMALL == "PAPER_SMALL"
    assert StrategyStage.PAPER_NORMAL == "PAPER_NORMAL"
    assert StrategyStage.TRUSTED == "TRUSTED"
    assert StrategyStage.DISABLED == "DISABLED"
    # Enum members are iterable
    stages = list(StrategyStage)
    assert len(stages) == 5


# ---------------------------------------------------------------------------
# Test 3: convert_to_signal produces a valid Signal with correct side-aware values
# ---------------------------------------------------------------------------

def test_convert_to_signal_yes_side():
    opp = Opportunity(
        source="tail_edge",
        market_id="mkt-003",
        ticker="KXHIGHNYC-2026-01-03-T68",
        city="NYC",
        target_date="2026-01-03",
        high_f=68.0,
        side="YES",
        market_price=0.40,
        predicted_fair_value=0.60,
        predicted_edge=0.20,
        confidence=0.75,
        epistemic_uncertainty=0.05,
        fair_value_core=0.62,
        executable_edge_core=0.18,
        reason_code="decile_edge",
    )
    sig = convert_to_signal(opp)

    assert isinstance(sig, Signal)
    assert sig.strategy_name == "tail_edge"
    assert sig.city == "NYC"
    assert sig.side == "YES"
    assert sig.fair_value == 0.62       # uses fair_value_core
    assert sig.executable_edge == 0.18  # uses executable_edge_core
    assert sig.effective_prob == 0.62   # YES side: fv
    assert sig.effective_price == 0.40
    assert abs(sig.effective_edge - (0.62 - 0.40)) < 1e-9
    assert sig.is_shadow is True        # sidecars always start shadow
    assert sig.source == "opportunity_layer"
    assert sig.market_type == "above"
    assert "decile_edge" in sig.subtitle


def test_convert_to_signal_no_side():
    opp = Opportunity(
        source="ladder_rv",
        market_id="mkt-004",
        ticker="KXHIGHCHI-2026-01-04-T75",
        city="CHI",
        target_date="2026-01-04",
        high_f=75.0,
        side="NO",
        market_price=0.70,
        predicted_fair_value=0.55,
        predicted_edge=0.15,
        confidence=0.80,
    )
    sig = convert_to_signal(opp)

    # NO side: effective_prob = 1 - fv, effective_price = 1 - market_price
    assert sig.effective_prob == pytest.approx(1.0 - 0.55)
    assert sig.effective_price == pytest.approx(1.0 - 0.70)
    assert sig.effective_edge == pytest.approx((1.0 - 0.55) - (1.0 - 0.70))
    assert sig.is_shadow is True


def test_convert_to_signal_no_uses_no_executable_price():
    """
    KB fix: opportunity_layer NO positions must use the NO executable price
    (= 1 - YES_market_price), not the YES market price.

    Using YES_price as entry_price for NO positions produces phantom leverage:
    contracts = size_usd / YES_price is ~11x too many when YES is 9%.
    The correct entry_price should be the NO price (~0.91 when YES is 9%).
    """
    opp = Opportunity(
        source="revision_momentum",
        market_id="mkt-006",
        ticker="KXHIGHTPE-2026-04-08",
        city="TPE",
        target_date="2026-04-08",
        high_f=87.8,
        side="NO",
        market_price=0.0685,  # YES price is very low
        predicted_fair_value=0.01,
        predicted_edge=0.05,
        confidence=0.5,
    )
    sig = convert_to_signal(opp)

    # executable_price must be the NO price (= 1 - YES), not the YES price
    expected_no_price = 1.0 - opp.market_price  # 0.9315
    assert sig.executable_price == pytest.approx(expected_no_price), (
        f"executable_price should be NO price {expected_no_price:.4f}, "
        f"not YES price {opp.market_price:.4f}"
    )
    # Must NOT be the YES market price (the bug we fixed)
    assert sig.executable_price != pytest.approx(opp.market_price), (
        "executable_price must not be the YES market price for NO positions"
    )


def test_convert_to_signal_falls_back_to_sidecar_values():
    """Without core enrichment, should use sidecar predicted values."""
    opp = Opportunity(
        source="revision_momentum",
        market_id="mkt-005",
        ticker="KXHIGHDFW-2026-01-05-T80",
        city="DFW",
        target_date="2026-01-05",
        side="YES",
        market_price=0.45,
        predicted_fair_value=0.65,
        predicted_edge=0.20,
        # fair_value_core and executable_edge_core are None
    )
    sig = convert_to_signal(opp)
    assert sig.fair_value == 0.65
    assert sig.executable_edge == 0.20


# ---------------------------------------------------------------------------
# Test: CycleSnapshot dataclass
# ---------------------------------------------------------------------------

def test_cycle_snapshot():
    snap = CycleSnapshot(
        cycle_number=42,
        markets=[{"id": "m1"}],
        forecasts=[],
        open_positions=[],
        params=None,
    )
    assert snap.cycle_number == 42
    assert len(snap.markets) == 1
