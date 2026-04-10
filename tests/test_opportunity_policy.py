"""Tests for opportunity/router.py + policy.py — Phase 2."""
import pytest
from dataclasses import replace

from opportunity.types import Opportunity, StrategyStage, CycleSnapshot
from opportunity.policy import apply_policy, _conservative_kelly
from opportunity.router import detect_regime, route_opportunities


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _opp(**kwargs) -> Opportunity:
    defaults = dict(
        source="tail_edge",
        market_id="mkt-001",
        ticker="KXHIGHNYC-T68",
        city="NYC",
        target_date="2026-01-01",
        side="YES",
        market_price=0.40,
        predicted_fair_value=0.60,
        predicted_edge=0.20,
        confidence=0.75,
        aleatoric_uncertainty=0.05,
        epistemic_uncertainty=0.05,
    )
    defaults.update(kwargs)
    return Opportunity(**defaults)


class _FakeParams:
    min_executable_edge = 0.02
    max_kelly_fraction = 0.25


_PARAMS = _FakeParams()
_BANKROLL = 1000.0


# ---------------------------------------------------------------------------
# Test 1: Negative edge → REJECT
# ---------------------------------------------------------------------------

def test_reject_negative_edge():
    opp = _opp(predicted_edge=-0.05, executable_edge_core=-0.05)
    result = apply_policy(
        opp, StrategyStage.PAPER_NORMAL, wins=10, losses=5,
        bankroll=_BANKROLL, params=_PARAMS, regime="STABLE",
    )
    assert result.policy_decision == "REJECT"
    assert result.approved_size_usd == 0.0


# ---------------------------------------------------------------------------
# Test 2: Sidecar in SHADOW stage → SHADOW_ONLY (even with good edge)
# ---------------------------------------------------------------------------

def test_shadow_stage_blocked():
    opp = _opp(predicted_edge=0.15, executable_edge_core=0.15)
    result = apply_policy(
        opp, StrategyStage.SHADOW, wins=50, losses=20,
        bankroll=_BANKROLL, params=_PARAMS, regime="STABLE",
    )
    assert result.policy_decision == "SHADOW_ONLY"
    assert result.approved_size_usd == 0.0


# ---------------------------------------------------------------------------
# Test 3: Tier 1 requires edge_lcb > cost
# ---------------------------------------------------------------------------

def test_tier1_requires_edge_lcb_above_cost():
    # aleatoric = 0.19 → edge_lcb = 0.20 - 0.19 = 0.01 < cost (0.02) → Tier 2
    opp = _opp(predicted_edge=0.20, executable_edge_core=0.20, aleatoric_uncertainty=0.19)
    result = apply_policy(
        opp, StrategyStage.PAPER_NORMAL, wins=20, losses=10,
        bankroll=_BANKROLL, params=_PARAMS, regime="STABLE",
    )
    assert result.tier == 2

    # aleatoric = 0.05 → edge_lcb = 0.15 > cost → Tier 1
    opp2 = _opp(predicted_edge=0.20, executable_edge_core=0.20, aleatoric_uncertainty=0.05)
    result2 = apply_policy(
        opp2, StrategyStage.PAPER_NORMAL, wins=20, losses=10,
        bankroll=_BANKROLL, params=_PARAMS, regime="STABLE",
    )
    assert result2.tier == 1


# ---------------------------------------------------------------------------
# Test 4: Tier 2 has smaller approved size than Tier 1
# ---------------------------------------------------------------------------

def test_tier2_reduces_size():
    opp1 = _opp(predicted_edge=0.20, executable_edge_core=0.20, aleatoric_uncertainty=0.05)
    opp2 = _opp(predicted_edge=0.20, executable_edge_core=0.20, aleatoric_uncertainty=0.19)

    r1 = apply_policy(opp1, StrategyStage.PAPER_NORMAL, wins=20, losses=10,
                      bankroll=_BANKROLL, params=_PARAMS, regime="STABLE")
    r2 = apply_policy(opp2, StrategyStage.PAPER_NORMAL, wins=20, losses=10,
                      bankroll=_BANKROLL, params=_PARAMS, regime="STABLE")

    assert r1.tier == 1
    assert r2.tier == 2
    assert r2.approved_size_usd < r1.approved_size_usd


# ---------------------------------------------------------------------------
# Test 5: Robust Kelly shrinks on thin data
# ---------------------------------------------------------------------------

def test_robust_kelly_shrinks_on_thin_data():
    """With 0 wins/losses (thin data), Kelly should be much smaller than with 20 wins."""
    size_thin = _conservative_kelly(0, 0, 0.40, _BANKROLL, _PARAMS, "STABLE")
    size_rich = _conservative_kelly(20, 5, 0.40, _BANKROLL, _PARAMS, "STABLE")
    assert size_thin < size_rich
    # Thin data: Beta(1,1) p10 = 0.10 — Kelly should be very small or zero
    assert size_thin < 20.0  # must not bet big on thin data


# ---------------------------------------------------------------------------
# Test 6: VOLATILE regime halves Kelly
# ---------------------------------------------------------------------------

def test_volatile_regime_halves_kelly():
    size_stable = _conservative_kelly(10, 5, 0.40, _BANKROLL, _PARAMS, "STABLE")
    size_volatile = _conservative_kelly(10, 5, 0.40, _BANKROLL, _PARAMS, "VOLATILE")
    assert size_volatile == pytest.approx(size_stable * 0.5, rel=1e-6)


# ---------------------------------------------------------------------------
# Router tests
# ---------------------------------------------------------------------------

def _make_forecast(city: str, date: str, temp: float):
    from shared.types import ModelForecast
    return ModelForecast(
        city=city,
        target_date=date,
        model_name="gfs",
        predicted_high_f=temp,
    )


def test_detect_regime_stable():
    # All models agree → low spread → STABLE
    fcs = [_make_forecast("NYC", "2026-01-01", 70.0 + i * 0.3) for i in range(4)]
    snap = CycleSnapshot(1, [], fcs, [], None)
    assert detect_regime(snap) == "STABLE"


def test_detect_regime_volatile():
    # Large model spread → VOLATILE
    fcs = [_make_forecast("NYC", "2026-01-01", 60.0 + i * 3.0) for i in range(6)]
    snap = CycleSnapshot(1, [], fcs, [], None)
    assert detect_regime(snap) == "VOLATILE"


def test_route_deduplicates_and_fuses():
    snap = CycleSnapshot(1, [], [], [], None)
    opp1 = _opp(source="sidecar_a", confidence=0.8)
    opp2 = _opp(source="sidecar_b", confidence=0.6)

    fused, regime = route_opportunities([opp1, opp2], snap)
    assert len(fused) == 1   # same (market_id, side) → fused into one
    assert fused[0].confidence == pytest.approx(0.7)   # average
    assert "fused" in fused[0].reason_code


def test_route_no_dedup_different_sides():
    snap = CycleSnapshot(1, [], [], [], None)
    opp_yes = _opp(source="sidecar_a", side="YES")
    opp_no = _opp(source="sidecar_b", side="NO")

    result, _ = route_opportunities([opp_yes, opp_no], snap)
    assert len(result) == 2  # different sides → not deduped
