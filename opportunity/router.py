"""
Opportunity Router — deduplicates, fuses, and regime-detects opportunities.

Takes raw Opportunity lists from multiple sidecars and returns a deduplicated,
enriched list ready for the policy engine.
"""
from __future__ import annotations

import math
import statistics
from typing import Sequence

from opportunity.types import Opportunity, CycleSnapshot


# Regime thresholds (°F std of rolling forecast errors)
_REGIME_STABLE_MAX = 2.0
_REGIME_TRANSITIONAL_MAX = 4.0


def detect_regime(snapshot: CycleSnapshot) -> str:
    """
    Estimate current weather regime from rolling forecast error std.

    Uses the forecast spread (model disagreement std) as a proxy for
    forecast uncertainty. Returns 'STABLE', 'TRANSITIONAL', or 'VOLATILE'.
    """
    spreads: list[float] = []
    # Group by (city, target_date) and compute std of model temps
    from collections import defaultdict
    groups: dict[tuple, list[float]] = defaultdict(list)
    for fc in snapshot.forecasts:
        key = (getattr(fc, "city", ""), getattr(fc, "target_date", ""))
        val = getattr(fc, "predicted_high_f", None)
        if val is not None:
            groups[key].append(val)
    for temps in groups.values():
        if len(temps) >= 2:
            spreads.append(statistics.stdev(temps))

    if not spreads:
        return "STABLE"

    avg_spread = statistics.mean(spreads)
    if avg_spread <= _REGIME_STABLE_MAX:
        return "STABLE"
    elif avg_spread <= _REGIME_TRANSITIONAL_MAX:
        return "TRANSITIONAL"
    else:
        return "VOLATILE"


def route_opportunities(
    all_opps: list[Opportunity],
    snapshot: CycleSnapshot,
) -> tuple[list[Opportunity], str]:
    """
    Deduplicate and fuse opportunities from all sidecars.

    Deduplication key: (market_id, side).
    Fusion rule: when multiple sidecars agree on the same opportunity,
    average their confidence and take the max epistemic_uncertainty.

    Returns (deduplicated_opportunities, regime).
    """
    regime = detect_regime(snapshot)

    # Group by (market_id, side)
    from collections import defaultdict
    groups: dict[tuple, list[Opportunity]] = defaultdict(list)
    for opp in all_opps:
        key = (opp.market_id, opp.side)
        groups[key].append(opp)

    fused: list[Opportunity] = []
    for (market_id, side), opps in groups.items():
        if len(opps) == 1:
            fused.append(opps[0])
            continue

        # Fuse: take the first as base, merge agreement signal
        base = opps[0]
        avg_conf = statistics.mean(o.confidence for o in opps)
        max_epi = max(o.epistemic_uncertainty for o in opps)
        # Weighted average of predicted_fair_value by confidence
        total_conf = sum(o.confidence for o in opps) or 1.0
        fv = sum(o.predicted_fair_value * o.confidence for o in opps) / total_conf
        edge = sum(o.predicted_edge * o.confidence for o in opps) / total_conf

        from dataclasses import replace
        merged = replace(
            base,
            confidence=avg_conf,
            epistemic_uncertainty=max_epi,
            predicted_fair_value=fv,
            predicted_edge=edge,
            reason_code=f"fused({','.join(o.source for o in opps)})",
            supporting_features={
                **base.supporting_features,
                "fused_sources": [o.source for o in opps],
                "n_agreeing": len(opps),
            },
        )
        fused.append(merged)

    return fused, regime
