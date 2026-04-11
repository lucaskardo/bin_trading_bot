"""Canonical market-family model for strategy-platform work."""

from __future__ import annotations

from dataclasses import dataclass, field


def canonical_family_id(city: str, target_date: str, venue: str = "polymarket") -> str:
    return f"{venue}:{city}:{target_date}"


@dataclass(frozen=True)
class ContractLeg:
    """One contract leg inside a market family."""

    contract_id: str
    ticker: str
    market_type: str
    side: str = "YES"
    venue: str = "polymarket"
    low_f: float | None = None
    high_f: float | None = None
    metadata: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ContractRelationship:
    """Relationship between two legs that matters to future package logic."""

    left_contract_id: str
    right_contract_id: str
    relationship_type: str
    metadata: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class MarketFamily:
    """Canonical grouping of related contracts for one city and target date."""

    city: str
    target_date: str
    legs: tuple[ContractLeg, ...]
    relationships: tuple[ContractRelationship, ...] = ()
    venue: str = "polymarket"
    family_id: str | None = None

    def __post_init__(self) -> None:
        normalized_family_id = self.family_id or canonical_family_id(
            self.city,
            self.target_date,
            self.venue,
        )
        object.__setattr__(self, "family_id", normalized_family_id)

        leg_ids = {leg.contract_id for leg in self.legs}
        for relationship in self.relationships:
            if relationship.left_contract_id not in leg_ids:
                raise ValueError(
                    f"Unknown relationship source leg: {relationship.left_contract_id}"
                )
            if relationship.right_contract_id not in leg_ids:
                raise ValueError(
                    f"Unknown relationship target leg: {relationship.right_contract_id}"
                )

    @property
    def contract_ids(self) -> tuple[str, ...]:
        return tuple(leg.contract_id for leg in self.legs)

    def legs_by_contract_id(self) -> dict[str, ContractLeg]:
        return {leg.contract_id: leg for leg in self.legs}
