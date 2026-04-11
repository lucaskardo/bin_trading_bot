"""Shared platform scaffolding for future multi-strategy development."""

from .interface import (
    ExposureAdjustment,
    OutcomeAttribution,
    PreparedStrategyInputs,
    StrategyInterface,
    StrategyOpportunity,
    StrategyPackage,
)
from .market_family import (
    ContractLeg,
    ContractRelationship,
    MarketFamily,
    canonical_family_id,
)
from .registry import (
    STRATEGY_REGISTRY,
    StrategyManifest,
    get_strategy_manifest,
    list_strategy_manifests,
)

__all__ = [
    "ContractLeg",
    "ContractRelationship",
    "ExposureAdjustment",
    "MarketFamily",
    "OutcomeAttribution",
    "PreparedStrategyInputs",
    "STRATEGY_REGISTRY",
    "StrategyInterface",
    "StrategyManifest",
    "StrategyOpportunity",
    "StrategyPackage",
    "canonical_family_id",
    "get_strategy_manifest",
    "list_strategy_manifests",
]
