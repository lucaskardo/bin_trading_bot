"""
Experiment platform — core types and snapshot builder.

Physically isolated from paper_bot.db and bot.db. Research-only.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any


# ---------------------------------------------------------------------------
# JSON serialization helper
# ---------------------------------------------------------------------------

def _json_default(o: Any) -> Any:
    """Custom JSON default: preserve sets as sorted lists, tuples as lists."""
    if isinstance(o, set):
        return sorted(list(o))
    if isinstance(o, tuple):
        return list(o)
    return str(o)


def _dumps(obj: Any) -> str:
    return json.dumps(obj, default=_json_default)


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class FrontierSnapshot:
    snapshot_id: str
    cycle_number: int
    source_env: str               # 'paper' | 'live'
    code_version: str
    params_hash: str
    params_snapshot: dict         # in-memory; stored as JSON in DB
    markets_json: str             # JSON — only markets whose ticker appears in signals
    forecasts_summary_json: str   # JSON list of {city, target_date, model_name, predicted_high_f}
    signals: list[dict]           # serialized Signal objects from generate_signals
    official_orders: list[dict]   # output of select_signals
    allocations: dict             # city → float
    open_positions: list[dict]
    bankroll: float
    component_health: dict        # component → score
    degradation_multiplier: float
    regime: str
    capture_scope: str            # always "core_only" for v1
    created_at: str
    content_hash: str             # SHA256 of signals + allocations + bankroll


@dataclass
class ExperimentVariant:
    name: str
    params_overrides: dict
    description: str = ""
    hypothesis: str = ""


@dataclass
class ExperimentRun:
    run_id: str
    snapshot_id: str
    name: str
    variants: list[ExperimentVariant]
    status: str = "pending"
    trust_level: str = "research"
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------

def _compute_content_hash(signals: list[dict], allocations: dict, bankroll: float) -> str:
    payload = _dumps({"signals": signals, "allocations": allocations, "bankroll": bankroll})
    return hashlib.sha256(payload.encode()).hexdigest()


def build_frontier_snapshot(
    cycle_number: int,
    source_env: str,
    params: Any,
    markets: list[dict],
    forecasts_summary: list[dict],
    signals: list[dict],
    official_orders: list[dict],
    allocations: dict,
    open_positions: list[dict],
    bankroll: float,
    component_health: dict,
    degradation_multiplier: float,
    regime: str,
    capture_scope: str = "core_only",
) -> FrontierSnapshot:
    from core.provenance import params_hash as _params_hash, code_version as _code_version

    if capture_scope == "full_market_observation":
        filtered_markets = markets
    else:
        # Filter markets to only those referenced by signals
        sig_tickers = {s.get("ticker") for s in signals if s.get("ticker")}
        filtered_markets = [m for m in markets if m.get("ticker") in sig_tickers or m.get("id") in sig_tickers]

    params_dict = asdict(params)

    return FrontierSnapshot(
        snapshot_id=uuid.uuid4().hex[:16],
        cycle_number=cycle_number,
        source_env=source_env,
        code_version=_code_version(),
        params_hash=_params_hash(params),
        params_snapshot=params_dict,
        markets_json=_dumps(filtered_markets),
        forecasts_summary_json=_dumps(forecasts_summary),
        signals=signals,
        official_orders=official_orders,
        allocations=allocations,
        open_positions=open_positions,
        bankroll=bankroll,
        component_health=component_health,
        degradation_multiplier=degradation_multiplier,
        regime=regime,
        capture_scope=capture_scope,
        created_at=datetime.now(timezone.utc).isoformat(),
        content_hash=_compute_content_hash(signals, allocations, bankroll),
    )


# ---------------------------------------------------------------------------
# Serialization helpers for DB storage
# ---------------------------------------------------------------------------

def snapshot_to_dict(snap: FrontierSnapshot) -> dict:
    return {
        "snapshot_id": snap.snapshot_id,
        "cycle_number": snap.cycle_number,
        "source_env": snap.source_env,
        "code_version": snap.code_version,
        "params_hash": snap.params_hash,
        "params_json": _dumps(snap.params_snapshot),
        "markets_json": snap.markets_json,
        "forecasts_summary_json": snap.forecasts_summary_json,
        "signals_json": _dumps(snap.signals),
        "official_orders_json": _dumps(snap.official_orders),
        "allocations_json": _dumps(snap.allocations),
        "open_positions_json": _dumps(snap.open_positions),
        "bankroll": snap.bankroll,
        "component_health_json": _dumps(snap.component_health),
        "degradation_multiplier": snap.degradation_multiplier,
        "regime": snap.regime,
        "capture_scope": snap.capture_scope,
        "content_hash": snap.content_hash,
        "created_at": snap.created_at,
    }


def dict_to_snapshot(row: dict) -> FrontierSnapshot:
    return FrontierSnapshot(
        snapshot_id=row["snapshot_id"],
        cycle_number=row["cycle_number"],
        source_env=row["source_env"],
        code_version=row["code_version"],
        params_hash=row["params_hash"],
        params_snapshot=json.loads(row["params_json"]),
        markets_json=row["markets_json"],
        forecasts_summary_json=row["forecasts_summary_json"],
        signals=json.loads(row["signals_json"]),
        official_orders=json.loads(row["official_orders_json"]),
        allocations=json.loads(row["allocations_json"]),
        open_positions=json.loads(row["open_positions_json"]),
        bankroll=row["bankroll"],
        component_health=json.loads(row["component_health_json"]),
        degradation_multiplier=row["degradation_multiplier"],
        regime=row["regime"],
        capture_scope=row.get("capture_scope", "core_only"),
        created_at=row["created_at"],
        content_hash=row["content_hash"],
    )
