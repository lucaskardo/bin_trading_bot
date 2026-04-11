"""Central registry for planned and implemented strategy manifests."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class StrategyManifest:
    strategy_id: str
    version: str
    display_name: str
    research_stage: str
    required_inputs: tuple[str, ...]
    default_params: dict[str, object] = field(default_factory=dict)
    status: str = "scaffolding"


STRATEGY_REGISTRY: dict[str, StrategyManifest] = {
    "exact_bin_corridor": StrategyManifest(
        strategy_id="exact_bin_corridor",
        version="0.1.0",
        display_name="Settlement-Aware Exact-Bin Corridor",
        research_stage="scaffolding",
        required_inputs=(
            "market_family",
            "public_market_snapshot",
            "forecast_snapshot",
            "truth_snapshot",
            "exposure_state",
        ),
        default_params={
            "max_corridor_width_bins": 2,
            "min_settlement_buffer_minutes": 30,
        },
        status="planned",
    ),
    "directional_recycling": StrategyManifest(
        strategy_id="directional_recycling",
        version="0.1.0",
        display_name="Forecast-Driven Directional Recycling",
        research_stage="scaffolding",
        required_inputs=(
            "market_family",
            "public_market_snapshot",
            "forecast_snapshot",
            "exposure_state",
        ),
        default_params={
            "max_recycling_legs": 3,
            "forecast_confidence_floor": 0.0,
        },
        status="planned",
    ),
    "forecast_divergence_relay": StrategyManifest(
        strategy_id="forecast_divergence_relay",
        version="0.1.0",
        display_name="Forecast-Divergence Relay",
        research_stage="scaffolding",
        required_inputs=(
            "market_family",
            "public_market_snapshot",
            "forecast_snapshot",
            "exposure_state",
        ),
        default_params={
            "min_divergence_f": 0.0,
            "max_family_hops": 2,
        },
        status="planned",
    ),
}


def list_strategy_manifests() -> list[StrategyManifest]:
    return [STRATEGY_REGISTRY[key] for key in sorted(STRATEGY_REGISTRY)]


def get_strategy_manifest(strategy_id: str) -> StrategyManifest:
    return STRATEGY_REGISTRY[strategy_id]
