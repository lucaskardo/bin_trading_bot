"""
Opportunity Discovery Layer — shared types and protocol.

Sidecars produce Opportunity objects; the core enriches and decides.
No sidecar ever writes to positions, fills, or portfolio.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional


# ---------------------------------------------------------------------------
# Stage enum
# ---------------------------------------------------------------------------

class StrategyStage(str, Enum):
    """Promotion ladder stages for sidecars."""
    SHADOW = "SHADOW"            # observe only — never execute
    PAPER_SMALL = "PAPER_SMALL"  # paper trades at half size
    PAPER_NORMAL = "PAPER_NORMAL"  # paper trades at full size
    TRUSTED = "TRUSTED"          # eligible for live execution
    DISABLED = "DISABLED"        # crashed too many times; paused


# ---------------------------------------------------------------------------
# Core data structures
# ---------------------------------------------------------------------------

@dataclass
class Opportunity:
    """
    A candidate trade discovered by a sidecar.

    Sidecar-filled fields are set at construction time.
    Core-enriched fields (fair_value_core, executable_edge_core,
    policy_decision, tier, approved_size_usd) are filled by the router
    and policy before the opportunity is acted on.
    """

    # --- Sidecar-filled: identity ---
    source: str                     # sidecar name, e.g. "tail_edge"
    market_id: str
    ticker: str
    city: str
    target_date: str                # "YYYY-MM-DD"
    market_type: str = "above"      # "above" | "between"

    # --- Sidecar-filled: market data ---
    high_f: Optional[float] = None
    low_f: Optional[float] = None
    side: str = "YES"               # "YES" | "NO"
    market_price: float = 0.5

    # --- Sidecar-filled: prediction ---
    predicted_fair_value: float = 0.5
    predicted_edge: float = 0.0

    # --- Sidecar-filled: uncertainty ---
    confidence: float = 0.0
    epistemic_uncertainty: float = 0.0   # model/data uncertainty (1/sqrt(n))
    aleatoric_uncertainty: float = 0.0   # irreducible weather uncertainty

    # --- Sidecar-filled: metadata ---
    reason_code: str = ""
    supporting_features: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    # --- Core-enriched (filled by router/policy, defaults to sidecar values) ---
    fair_value_core: Optional[float] = None      # compute_fair_value() result
    executable_edge_core: Optional[float] = None  # edge after fees/slippage
    policy_decision: str = "PENDING"             # REJECT | SHADOW_ONLY | PAPER_SMALL | PAPER_NORMAL
    tier: Optional[int] = None                   # 1 = normal size, 2 = reduced size
    approved_size_usd: Optional[float] = None    # final Kelly-sized amount


@dataclass
class CycleSnapshot:
    """Read-only view of cycle state passed to all sidecars."""
    cycle_number: int
    markets: list[dict[str, Any]]
    forecasts: list[Any]            # list[ModelForecast]
    open_positions: list[dict[str, Any]]
    params: Any                     # Params
    conn: Any = None                # sqlite3.Connection — sidecars use this for read-only queries


# ---------------------------------------------------------------------------
# Signal conversion
# ---------------------------------------------------------------------------

def convert_to_signal(opp: Opportunity) -> "Signal":  # noqa: F821
    """
    Convert an accepted Opportunity into a Signal for execution.

    Uses core-enriched values where available, falls back to sidecar values.
    All sidecars start as shadow (is_shadow=True) — the policy promotes them.
    """
    from strategies.base import Signal

    fv = opp.fair_value_core if opp.fair_value_core is not None else opp.predicted_fair_value
    exec_edge = opp.executable_edge_core if opp.executable_edge_core is not None else opp.predicted_edge

    # Effective (side-aware) probability: for YES side it's fv, for NO it's 1-fv
    if opp.side == "NO":
        effective_prob = 1.0 - fv
        effective_price = 1.0 - opp.market_price
    else:
        effective_prob = fv
        effective_price = opp.market_price

    effective_edge = effective_prob - effective_price
    supporting_features = dict(getattr(opp, "supporting_features", {}) or {})
    revision_confirmed = bool(supporting_features.get("revision_confirmed", False))
    revision_delta_f = supporting_features.get("revision_delta_f")

    return Signal(
        strategy_name=opp.source,
        market_id=opp.market_id,
        ticker=opp.ticker,
        source="opportunity_layer",
        city=opp.city,
        target_date=opp.target_date,
        market_type=opp.market_type,
        high_f=opp.high_f,
        low_f=opp.low_f,
        market_price=opp.market_price,
        fair_value=fv,
        # For NO side, the executable price is the NO price (= 1 - YES_market_price),
        # not the YES price. Using YES price as entry_price for NO positions produces
        # phantom leverage (contracts = size / YES_price is ~11x too many when YES is 9%).
        executable_price=effective_price,
        edge=opp.predicted_edge,
        executable_edge=exec_edge,
        confidence=opp.confidence,
        revision_confirmed=revision_confirmed,
        revision_delta_f=revision_delta_f,
        supporting_features=supporting_features,
        effective_prob=effective_prob,
        effective_price=effective_price,
        effective_edge=effective_edge,
        side=opp.side,
        is_shadow=True,   # sidecars are always shadow until policy grants execution
        created_at=opp.created_at,
        subtitle=f"opp:{opp.reason_code}",
    )


# ---------------------------------------------------------------------------
# Sidecar protocol
# ---------------------------------------------------------------------------

class OpportunitySidecar(abc.ABC):
    """
    Protocol for opportunity discovery sidecars.

    Sidecars are read-only: they receive a CycleSnapshot and return a list
    of Opportunity objects. They MUST NOT write to any DB table.
    """

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """Unique sidecar identifier, e.g. 'tail_edge'."""
        ...

    @property
    def stage(self) -> StrategyStage:
        """Current promotion stage. Subclasses may override."""
        return StrategyStage.SHADOW

    @abc.abstractmethod
    def generate_opportunities(self, snapshot: CycleSnapshot) -> list[Opportunity]:
        """
        Scan the snapshot and return candidate opportunities.

        Must never raise — catch all exceptions internally and return [].
        """
        ...
