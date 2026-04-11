"""Minimal common contract for future multi-strategy implementations."""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .market_family import MarketFamily
from .registry import StrategyManifest


@dataclass(frozen=True)
class PreparedStrategyInputs:
    family: MarketFamily
    features: Mapping[str, Any] = field(default_factory=dict)
    raw_inputs: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StrategyOpportunity:
    strategy_id: str
    family_id: str
    opportunity_id: str
    thesis: str
    supporting_data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StrategyPackage:
    strategy_id: str
    family_id: str
    package_id: str
    legs: Sequence[str]
    package_type: str
    parameters: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExposureAdjustment:
    strategy_id: str
    family_id: str
    action: str
    rationale: str
    adjustments: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OutcomeAttribution:
    strategy_id: str
    family_id: str
    outcome: str
    rationale: str
    metrics: Mapping[str, Any] = field(default_factory=dict)


class StrategyInterface(abc.ABC):
    """Shared lifecycle every strategy must satisfy before implementation."""

    manifest: StrategyManifest

    @abc.abstractmethod
    def prepare_inputs(self, family: MarketFamily, raw_inputs: Mapping[str, Any]) -> PreparedStrategyInputs:
        """Normalize raw family-level inputs into strategy-ready features."""

    @abc.abstractmethod
    def scan_opportunities(
        self,
        prepared_inputs: PreparedStrategyInputs,
    ) -> Sequence[StrategyOpportunity]:
        """Find actionable opportunities inside one market family."""

    @abc.abstractmethod
    def build_package(self, opportunity: StrategyOpportunity) -> StrategyPackage:
        """Turn one opportunity into an auditable strategy package."""

    @abc.abstractmethod
    def manage_exposure(
        self,
        package: StrategyPackage,
        exposure_state: Mapping[str, Any],
    ) -> ExposureAdjustment:
        """Express the next exposure action for an already-built package."""

    @abc.abstractmethod
    def attribute_outcome(
        self,
        package: StrategyPackage,
        truth_snapshot: Mapping[str, Any],
    ) -> OutcomeAttribution:
        """Attribute realized results back to the strategy package."""
