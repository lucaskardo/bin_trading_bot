# Strategy Platform Architecture

## Scope of this layer

This repo now has a shared strategy-platform substrate in `strategy_platform/`.
It exists to support future Polymarket public-data strategies without binding the codebase to a single signal-generation path.

The shared substrate currently includes:

- `strategy_platform.market_family`
  - Canonical market-family model keyed by `city`, `target_date`, and `family_id`
  - Explicit family legs and leg-to-leg relationship records
- `strategy_platform.registry`
  - Central manifest for known strategies
  - One place to inspect strategy ids, versions, required inputs, default params, and status
- `strategy_platform.interface`
  - Common lifecycle contract for future strategies:
    - prepare inputs
    - scan opportunities
    - build package
    - manage exposure
    - attribute outcome

## Why this exists

The current runtime still contains older strategy-router code that is centered on trade signals and concrete class wiring.
That is usable for the existing path, but it is too narrow for the next strategy family set:

- settlement-aware exact-bin corridor trading
- forecast-driven directional trading with opportunistic full-set recycling
- forecast-divergence relay

Those strategies need a shared family model and a common package lifecycle before any strategy-specific logic is added.

## How strategies plug in

Each future strategy should:

1. Add a manifest entry in `strategy_platform.registry`
2. Implement `strategy_platform.interface.StrategyInterface`
3. Operate on `strategy_platform.market_family.MarketFamily`
4. Keep strategy-specific heuristics inside the strategy package, not in shared routing code

## Intentionally not implemented yet

This sweep does not implement:

- live trading or wallet-authenticated paths
- order placement
- Gate B
- strategy logic for corridor, recycling, or relay
- scheduler redesign
- replacement of the current `strategy_router/brain.py` execution path

This is the first hardened framework layer only.
