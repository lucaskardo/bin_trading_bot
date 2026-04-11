from __future__ import annotations

from strategy_platform.interface import (
    ExposureAdjustment,
    OutcomeAttribution,
    PreparedStrategyInputs,
    StrategyInterface,
    StrategyOpportunity,
    StrategyPackage,
)
from strategy_platform.market_family import (
    ContractLeg,
    ContractRelationship,
    MarketFamily,
    canonical_family_id,
)
from strategy_platform.registry import get_strategy_manifest, list_strategy_manifests


def test_market_family_builds_canonical_identity_and_relationships():
    family = MarketFamily(
        city="NYC",
        target_date="2026-04-12",
        legs=(
            ContractLeg(contract_id="c1", ticker="PM-NYC-80", market_type="above", high_f=80.0),
            ContractLeg(contract_id="c2", ticker="PM-NYC-81", market_type="above", high_f=81.0),
        ),
        relationships=(
            ContractRelationship(
                left_contract_id="c1",
                right_contract_id="c2",
                relationship_type="adjacent_bin",
            ),
        ),
    )

    assert family.family_id == canonical_family_id("NYC", "2026-04-12")
    assert family.contract_ids == ("c1", "c2")
    assert family.legs_by_contract_id()["c2"].ticker == "PM-NYC-81"


def test_strategy_registry_contains_required_placeholder_entries():
    manifests = {manifest.strategy_id: manifest for manifest in list_strategy_manifests()}

    assert set(manifests) == {
        "directional_recycling",
        "exact_bin_corridor",
        "forecast_divergence_relay",
    }
    assert manifests["exact_bin_corridor"].required_inputs[0] == "market_family"
    assert manifests["forecast_divergence_relay"].status == "planned"


def test_strategy_interface_can_be_implemented_with_minimal_lifecycle():
    manifest = get_strategy_manifest("exact_bin_corridor")
    family = MarketFamily(
        city="NYC",
        target_date="2026-04-12",
        legs=(ContractLeg(contract_id="c1", ticker="PM-NYC-80", market_type="above"),),
    )

    strategy_manifest = manifest

    class DummyStrategy(StrategyInterface):
        manifest = strategy_manifest

        def prepare_inputs(self, family, raw_inputs):
            return PreparedStrategyInputs(family=family, features={"prepared": True}, raw_inputs=raw_inputs)

        def scan_opportunities(self, prepared_inputs):
            return [
                StrategyOpportunity(
                    strategy_id=self.manifest.strategy_id,
                    family_id=prepared_inputs.family.family_id,
                    opportunity_id="opp-1",
                    thesis="test opportunity",
                )
            ]

        def build_package(self, opportunity):
            return StrategyPackage(
                strategy_id=opportunity.strategy_id,
                family_id=opportunity.family_id,
                package_id="pkg-1",
                legs=("c1",),
                package_type="corridor",
            )

        def manage_exposure(self, package, exposure_state):
            return ExposureAdjustment(
                strategy_id=package.strategy_id,
                family_id=package.family_id,
                action="hold",
                rationale="scaffolding",
            )

        def attribute_outcome(self, package, truth_snapshot):
            return OutcomeAttribution(
                strategy_id=package.strategy_id,
                family_id=package.family_id,
                outcome="pending",
                rationale="scaffolding",
            )

    strategy = DummyStrategy()
    prepared = strategy.prepare_inputs(family, {"forecast_snapshot": []})
    opportunity = strategy.scan_opportunities(prepared)[0]
    package = strategy.build_package(opportunity)
    exposure = strategy.manage_exposure(package, {})
    outcome = strategy.attribute_outcome(package, {})

    assert prepared.features["prepared"] is True
    assert package.package_type == "corridor"
    assert exposure.action == "hold"
    assert outcome.outcome == "pending"
