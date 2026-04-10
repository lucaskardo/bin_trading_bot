"""
Sidecar registry — list of all active OpportunitySidecar instances.

All three discovery sidecars start at SHADOW stage. The PromotionLadder
in brain.py Step 8 evaluates their performance and advances them over time.
"""
from __future__ import annotations

from opportunity.types import OpportunitySidecar
from opportunity.sidecars.tail_edge import TailEdgeSidecar
from opportunity.sidecars.ladder_rv import LadderRVSidecar
from opportunity.sidecars.revision_momentum import RevisionMomentumSidecar

_SIDECAR_REGISTRY: list[OpportunitySidecar] = [
    TailEdgeSidecar(),
    LadderRVSidecar(),
    RevisionMomentumSidecar(),
]
