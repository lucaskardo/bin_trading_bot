"""Red test for the first passive full-market observation capture seam."""

from __future__ import annotations

import json

from experiments.types import build_frontier_snapshot
from shared.params import Params


def test_full_market_observation_scope_preserves_non_signal_markets():
    params = Params()
    signal = {
        "ticker": "SIG-NYC-75",
        "city": "NYC",
        "target_date": "2026-06-01",
        "strategy_name": "value_entry",
        "side": "YES",
    }
    markets = [
        {"ticker": "SIG-NYC-75", "city": "NYC", "id": "mkt-signal"},
        {"ticker": "OBS-LA-80", "city": "LA", "id": "mkt-observed-only"},
    ]

    snapshot = build_frontier_snapshot(
        cycle_number=1,
        source_env="paper",
        params=params,
        markets=markets,
        forecasts_summary=[],
        signals=[signal],
        official_orders=[],
        allocations={},
        open_positions=[],
        bankroll=1000.0,
        component_health={},
        degradation_multiplier=1.0,
        regime="STABLE",
        capture_scope="full_market_observation",
    )

    stored_markets = json.loads(snapshot.markets_json)
    assert snapshot.capture_scope == "full_market_observation"
    assert [m["ticker"] for m in stored_markets] == ["SIG-NYC-75", "OBS-LA-80"]
