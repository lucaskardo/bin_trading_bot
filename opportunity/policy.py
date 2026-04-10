"""
Opportunity Policy Engine — decides REJECT / SHADOW_ONLY / PAPER_SMALL / PAPER_NORMAL.

Rules (in order):
  1. Negative edge → REJECT
  2. Edge < trading cost → SHADOW_ONLY
  3. Sidecar stage == SHADOW → SHADOW_ONLY
  4. Tiered entry using edge LCB (lower confidence bound):
     - Tier 1 (normal): edge_lcb > cost (robust edge)
     - Tier 2 (small):  edge_point > cost but lcb ≤ 0 (uncertain but positive point estimate)
  5. VOLATILE regime → halve Kelly sizes
"""
from __future__ import annotations

import math
from dataclasses import replace
from typing import Any, Optional

from opportunity.types import Opportunity, StrategyStage


# Default minimum trading cost (fee + slippage proxy) if not derivable from params
_DEFAULT_MIN_COST = 0.02


def _trading_cost(params: Any) -> float:
    """Extract min edge threshold from params, falling back to default."""
    if params is None:
        return _DEFAULT_MIN_COST
    return getattr(params, "min_executable_edge", _DEFAULT_MIN_COST)


def _conservative_kelly(
    wins: int,
    losses: int,
    market_price: float,
    budget: float,
    params: Any,
    regime: str,
) -> float:
    """
    Kelly fraction using scipy.stats.beta 10th-percentile win probability.

    When data is thin (wins + losses < 2), uses uniform prior (Beta(1,1))
    which yields p=0.10 — very conservative.

    Halved again for VOLATILE regime.
    """
    try:
        from scipy.stats import beta as beta_dist
        p = beta_dist.ppf(0.10, wins + 1, losses + 1)
    except Exception:
        # scipy unavailable — fall back to naive
        n = wins + losses
        p = wins / n if n > 0 else 0.3

    price = market_price
    if price <= 0 or price >= 1 or p <= 0:
        return 0.0

    q = 1.0 - p
    odds = (1.0 - price) / price
    kelly_f = (p * odds - q) / odds if odds > 0 else 0.0
    if kelly_f <= 0:
        return 0.0

    kelly_f *= 0.5  # half-Kelly

    max_f = getattr(params, "max_kelly_fraction", 0.25) if params else 0.25
    kelly_f = min(kelly_f, max_f)

    if regime == "VOLATILE":
        kelly_f *= 0.5

    return kelly_f * budget


def apply_policy(
    opp: Opportunity,
    sidecar_stage: StrategyStage,
    wins: int,
    losses: int,
    bankroll: float,
    params: Any,
    regime: str,
) -> Opportunity:
    """
    Enrich `opp` with policy_decision, tier, and approved_size_usd.

    Returns a new Opportunity (dataclass is immutable by convention).
    """
    cost = _trading_cost(params)

    # Use core edge if available, else sidecar predicted edge
    edge_point = (
        opp.executable_edge_core
        if opp.executable_edge_core is not None
        else opp.predicted_edge
    )

    # Rule 1: Reject negative edge
    if edge_point <= 0:
        return replace(opp, policy_decision="REJECT", tier=None, approved_size_usd=0.0)

    # Rule 2: Edge below trading cost → shadow only (observe, don't trade)
    if edge_point < cost:
        return replace(opp, policy_decision="SHADOW_ONLY", tier=None, approved_size_usd=0.0)

    # Rule 3: Sidecar in SHADOW stage → shadow only
    if sidecar_stage == StrategyStage.SHADOW:
        return replace(opp, policy_decision="SHADOW_ONLY", tier=None, approved_size_usd=0.0)

    # Rule 4: Tiered entry using edge LCB
    # edge_lcb = edge_point - aleatoric_uncertainty (simple conservative lower bound)
    edge_lcb = edge_point - opp.aleatoric_uncertainty

    if edge_lcb > cost:
        # Tier 1: robust edge — full Kelly sizing
        tier = 1
        size = _conservative_kelly(wins, losses, opp.market_price, bankroll, params, regime)
        decision = "PAPER_NORMAL" if sidecar_stage == StrategyStage.PAPER_NORMAL else "PAPER_SMALL"
        # Honor the actual stage
        if sidecar_stage in (StrategyStage.PAPER_NORMAL, StrategyStage.TRUSTED):
            decision = "PAPER_NORMAL"
        else:
            decision = "PAPER_SMALL"
    elif edge_point > cost:
        # Tier 2: uncertain edge — half the already-conservative Kelly
        tier = 2
        size = _conservative_kelly(wins, losses, opp.market_price, bankroll, params, regime) * 0.5
        decision = "PAPER_SMALL"
    else:
        return replace(opp, policy_decision="SHADOW_ONLY", tier=None, approved_size_usd=0.0)

    return replace(
        opp,
        policy_decision=decision,
        tier=tier,
        approved_size_usd=max(0.0, size),
    )
