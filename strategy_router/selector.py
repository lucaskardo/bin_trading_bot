"""
Phase 2.3 — Signal Selector.

Filters and sizes signals before execution:
  - Shadow signals → logged with is_shadow=True, never executed
  - Cluster exposure cap enforcement
  - Per-city position limit enforcement
  - Sort by executable_edge × confidence
  - Kelly-based position sizing within allocated capital
"""

from __future__ import annotations

import math
import sqlite3
from typing import Any, Optional

from shared.params import Params, PARAMS, get_cluster
from shared.portfolio import compute_portfolio_value
from strategies.base import Signal
from risk.guards import estimate_portfolio_var95
from execution.orderbook import compute_round_trip_cost


def select_signals(
    signals: list[Signal],
    allocations: dict[str, float],      # strategy_name → USD available
    open_positions: list[dict[str, Any]],
    bankroll: float,
    params: Params = PARAMS,
    paper_mode: bool = False,
    component_health: dict[str, float] | None = None,
    degradation_multiplier: float = 1.0,
    conn: Optional[sqlite3.Connection] = None,
) -> list[dict[str, Any]]:
    """
    Filter and size signals for execution.

    Returns a list of execution orders:
      {signal, size_usd, reason_skipped (if filtered)}
    Only orders without reason_skipped should be sent to exchange.
    """
    # Total portfolio value = remaining cash + committed capital in open positions.
    # Risk limits are expressed as % of total portfolio, not remaining cash.
    # Using remaining cash makes limits increasingly restrictive as capital is deployed.
    portfolio_value = compute_portfolio_value(bankroll, open_positions)

    # Pre-compute cluster exposure from open positions
    cluster_exposure = _cluster_exposure(open_positions, bankroll)

    # Pre-compute per-city open position counts
    city_counts: dict[str, int] = {}
    for pos in open_positions:
        city = pos.get("city", "")
        city_counts[city] = city_counts.get(city, 0) + 1

    # Sort all signals by executable_edge × confidence (best first)
    ranked = sorted(signals, key=lambda s: s.executable_edge * s.confidence, reverse=True)

    orders: list[dict[str, Any]] = []
    # Track cluster exposure added this cycle (to prevent intra-cycle breaches)
    cycle_cluster_add: dict[str, float] = {}
    # Track remaining per-strategy budget so we don't overspend in one cycle
    remaining_budget = dict(allocations)
    # Track accepted pseudo-positions this cycle for VaR gating
    cycle_positions: list[dict[str, Any]] = []
    # Track ladder basket counts: (city, target_date, market_type, side) → count
    # Prevents taking multiple correlated rungs on the same ladder surface in one cycle.
    basket_counts: dict[tuple, int] = {}
    # Pre-populate basket counts from existing open positions
    for pos in open_positions:
        _bk = (pos.get("city", ""), pos.get("target_date", ""),
               pos.get("market_type", "above"), pos.get("side", "YES"))
        basket_counts[_bk] = basket_counts.get(_bk, 0) + 1

    # Track exact active trade keys to block duplicate same-strategy+ticker+side
    # both from already-open positions and from orders accepted earlier this cycle.
    active_trade_keys: set[tuple[str, str, str]] = set()
    for pos in open_positions:
        if str(pos.get("status", "")).upper() not in ("CLOSED", "EXITED", "LOST", "WON"):
            active_trade_keys.add((
                str(pos.get("strategy_name", "")),
                str(pos.get("ticker", "")),
                str(pos.get("side", "")),
            ))

    for sig in ranked:
        order: dict[str, Any] = {"signal": sig}

        # --- Gate 1: Shadow — log only ---
        # In paper mode, all strategies trade (data decides which are profitable).
        # In live mode, only manually-approved strategies execute.
        _is_live = paper_mode or _strategy_is_live(sig.strategy_name, conn=conn)
        if sig.is_shadow or not _is_live:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "shadow"
            orders.append(order)
            continue

        # --- Gate 1.5: duplicate exact trade key ---
        _trade_key = (
            str(getattr(sig, "strategy_name", "")),
            str(getattr(sig, "ticker", "")),
            str(getattr(sig, "side", "")),
        )
        if _trade_key in active_trade_keys:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "duplicate_open_position"
            orders.append(order)
            continue

        # --- Gate 4.6: re-entry cooldown after recent close on same strategy+ticker+side ---
        _cooldown_minutes = int(getattr(params, "reentry_cooldown_minutes", 180) or 180)
        if conn is not None and _cooldown_minutes > 0:
            try:
                _recent = conn.execute(
                    """
                    SELECT 1
                    FROM positions
                    WHERE strategy_name=?
                      AND ticker=?
                      AND side=?
                      AND closed_at IS NOT NULL
                      AND julianday(closed_at) > julianday('now', ?)
                    LIMIT 1
                    """,
                    (
                        getattr(sig, "strategy_name", ""),
                        getattr(sig, "ticker", ""),
                        getattr(sig, "side", ""),
                        f"-{_cooldown_minutes} minutes",
                    ),
                ).fetchone()
            except Exception:
                _recent = None
            if _recent:
                order["size_usd"] = 0.0
                order["reason_skipped"] = "reentry_cooldown"
                orders.append(order)
                continue

        # --- Gate 2: Per-city limit ---
        if city_counts.get(sig.city, 0) >= params.max_positions_per_city:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "city_limit"
            orders.append(order)
            continue

        # --- Gate 2b: Ladder basket cap ---
        # Limit signals per (city, target_date, market_type, side) to avoid over-concentration
        # on correlated rungs of the same ladder surface (e.g., above-80 YES + above-85 YES).
        _basket_key = (sig.city, sig.target_date, sig.market_type, sig.side)
        if basket_counts.get(_basket_key, 0) >= params.max_signals_per_basket:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "ladder_basket_cap"
            orders.append(order)
            continue

        # --- Gate 3: Cluster exposure cap ---
        cluster = get_cluster(sig.city, params)
        current_exposure = cluster_exposure.get(cluster, 0.0)
        cycle_add = cycle_cluster_add.get(cluster, 0.0)
        if cluster and (current_exposure + cycle_add) / max(portfolio_value, 1.0) >= params.max_cluster_exposure_pct:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "cluster_cap"
            orders.append(order)
            continue

        # --- Gate 4: City gross exposure cap ---
        current_city_exposure = sum(float(p.get("size_usd", 0.0) or 0.0) for p in open_positions if p.get("city") == sig.city)
        current_city_exposure += sum(float(p.get("size_usd", 0.0) or 0.0) for p in cycle_positions if p.get("city") == sig.city)
        if (current_city_exposure / max(portfolio_value, 1.0)) >= params.max_city_exposure_pct:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "city_exposure_cap"
            orders.append(order)
            continue

        # --- Gate 5: Remaining allocated capital ---
        strategy_budget = remaining_budget.get(sig.strategy_name, 0.0)
        if strategy_budget <= 0:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "no_budget"
            orders.append(order)
            continue

        # --- Gate 5b: Round-trip cost check ---
        # Reject signals where edge doesn't justify fees + slippage for both legs
        exchange = getattr(sig, "source", "polymarket")
        rt_cost = compute_round_trip_cost(
            price=sig.executable_price,
            side=sig.side,
            params=params,
            exchange=exchange,
        )
        if sig.executable_edge < rt_cost * params.round_trip_safety_factor:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "round_trip_cost"
            orders.append(order)
            continue

        # --- Gate 5c: revision_momentum must prove its own thesis ---
        # Root-cause containment:
        # revision_momentum should only trade when revision evidence is actually present.
        # If the signal cannot prove revision confirmation and a concrete revision delta,
        # do not allow it to trade.
        _sf = getattr(sig, "supporting_features", None) or {}
        _rm_confirmed = _sf.get("revision_confirmed", getattr(sig, "revision_confirmed", None))
        _rm_delta = _sf.get("revision_delta_f", getattr(sig, "revision_delta_f", None))

        if getattr(sig, "strategy_name", "") == "revision_momentum":
            if (not bool(_rm_confirmed)) or (_rm_delta is None):
                order["size_usd"] = 0.0
                order["reason_skipped"] = "rm_missing_revision_proof"
                orders.append(order)
                continue

        # --- Gate 5c: revision_momentum cheap-YES hard block ---
        # Empirical leak containment:
        # recent losses are overwhelmingly concentrated in revision_momentum YES
        # entries below 10c, where fee burden is high and realized outcomes have
        # been strongly negative. Keep this scoped to the strategy and side that
        # are actually bleeding.
        _exec_price_for_gate = float(
            getattr(sig, "executable_price", None)
            or getattr(sig, "effective_price", None)
            or getattr(sig, "market_price", 0.0)
            or 0.0
        )
        if (
            getattr(sig, "strategy_name", "") == "revision_momentum"
            and getattr(sig, "side", "") == "YES"
            and _exec_price_for_gate < 0.10
        ):
            order["size_usd"] = 0.0
            order["reason_skipped"] = "rm_cheap_yes_block"
            orders.append(order)
            continue

        # --- Size: Kelly × confidence within remaining budget ---
        size_usd = _kelly_size(sig, strategy_budget, params, conn=conn)
        size_usd *= getattr(sig, "confidence", 1.0)   # scale by forecast confidence
        _bankroll_pct = 0.03 if paper_mode else 0.05
        size_usd = min(size_usd, bankroll * _bankroll_pct)  # absolute cap: fraction of bankroll
        _max_pos = min(params.max_position_usd, 300.0) if paper_mode else params.max_position_usd
        size_usd = min(size_usd, _max_pos)  # hard ceiling per position
        size_usd = min(size_usd, strategy_budget)  # never exceed remaining budget
        _policy_cap = getattr(sig, "policy_max_size_usd", None)
        if _policy_cap is not None:
            try:
                size_usd = min(size_usd, float(_policy_cap))
            except Exception:
                pass

        # --- Health-based size scaling ---
        # When a component's health is degraded (<0.50), scale down sizes proportionally.
        # When health is critical (<0.20), skip the signal entirely.
        if component_health:
            _HEALTH_DEGRADED = 0.50
            _HEALTH_SKIP = 0.20
            min_health = min(component_health.values()) if component_health else 1.0
            if min_health < _HEALTH_SKIP:
                order["size_usd"] = 0.0
                order["reason_skipped"] = "health_critical"
                orders.append(order)
                continue
            if min_health < _HEALTH_DEGRADED:
                size_usd *= min_health / _HEALTH_DEGRADED

        # --- Degradation-level global size cap ---
        if degradation_multiplier != 1.0:
            if degradation_multiplier <= 0.0:
                order["size_usd"] = 0.0
                order["reason_skipped"] = "degradation_halt"
                orders.append(order)
                continue
            size_usd *= degradation_multiplier

        if size_usd <= 0:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "kelly_too_small"
            orders.append(order)
            continue

        # --- Gate 5c: Minimum position size ---
        # Silently skip positions too small to be worth executing.  This is NOT
        # a failure — it just means Kelly + constraints produced a sub-minimum
        # size.  Using a dedicated gate here means the PRE-TRADE FAIL assertion
        # in brain.py remains reserved for genuinely broken states (NaN, negative).
        if size_usd < params.min_position_size_usd:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "below_min_size"
            orders.append(order)
            continue

        # --- Gate 6: Portfolio VaR95 proxy ---
        proposed_position = {
            "city": sig.city,
            "size_usd": size_usd,
            "side": sig.side,
            "market_type": sig.market_type,
        }
        combined_positions = list(open_positions) + cycle_positions
        var95_usd = estimate_portfolio_var95(combined_positions, portfolio_value, proposed_position, params, conn=conn)
        if (var95_usd / max(portfolio_value, 1.0)) > params.max_portfolio_var95_pct:
            order["size_usd"] = 0.0
            order["reason_skipped"] = "var95_cap"
            order["portfolio_var95_usd"] = var95_usd
            orders.append(order)
            continue

        order["size_usd"] = size_usd
        order["reason_skipped"] = None
        order["portfolio_var95_usd"] = var95_usd

        # Update tracking
        active_trade_keys.add(_trade_key)
        remaining_budget[sig.strategy_name] -= size_usd
        city_counts[sig.city] = city_counts.get(sig.city, 0) + 1
        basket_counts[_basket_key] = basket_counts.get(_basket_key, 0) + 1
        if cluster:
            cycle_cluster_add[cluster] = cycle_cluster_add.get(cluster, 0.0) + size_usd
        cycle_positions.append(proposed_position)

        orders.append(order)

    return orders


def _kelly_size(
    sig: Signal,
    budget: float,
    params: Params,
    conn: Optional[sqlite3.Connection] = None,
) -> float:
    """
    Fractional Kelly position size with optional Beta-posterior uncertainty correction.

    When conn is provided, queries city win/loss history from trade_outcomes and
    uses Beta(wins+1, losses+1).ppf(0.10) as a conservative probability estimate.
    This shrinks Kelly for cities with limited history (high epistemic uncertainty)
    and approaches the point estimate as history accumulates.

    Without conn (or when city has no history), falls back to effective_prob * 0.85.

    kelly_f = (p * odds - q) / odds   where odds = (1 - price) / price

    Clamp to [min_kelly_fraction, max_kelly_fraction] of budget.
    """
    p = sig.effective_prob
    price = sig.effective_price
    if price <= 0 or price >= 1 or p <= 0:
        return 0.0

    # Beta-posterior uncertainty correction: use conservative 10th-percentile win prob.
    # Only applied when conn is provided; no haircut without conn (preserves original behavior).
    city = getattr(sig, "city", "")
    if conn is not None and city:
        try:
            row = conn.execute(
                """SELECT SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                          SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END) as losses
                   FROM trade_outcomes
                   WHERE city = ?
                     AND (source_env IN ('paper', 'live') OR source_env IS NULL)""",
                (city,),
            ).fetchone()
            if row and row[0] is not None and (row[0] + row[1]) >= 1:
                wins = int(row[0])
                losses = int(row[1])
                try:
                    from scipy.stats import beta as _beta
                    conservative_p = _beta(wins + 1, losses + 1).ppf(0.10)
                    p = min(p, max(conservative_p, p * 0.50))  # floor at 50% of point estimate
                except ImportError:
                    p = p * 0.85  # scipy unavailable → conservative haircut
        except Exception as _exc:
            import logging as _log_kelly
            _log_kelly.getLogger(__name__).debug("beta kelly fallback: %s", _exc)

    q = 1.0 - p
    odds = (1.0 - price) / price   # net odds per dollar risked
    kelly_f = (p * odds - q) / odds if odds > 0 else 0.0

    if kelly_f <= 0:
        return 0.0  # Kelly says don't bet — skip regardless of min fraction

    # Fractional Kelly (half Kelly)
    kelly_f = kelly_f * 0.5

    # Exp 1/3: City-level Kelly cap — SEO has WR=72% and forecast std 5.2°F,
    # so cap its Kelly to limit exposure on the weakest city.
    _CITY_MAX_KELLY: dict[str, float] = {
        "SEO": 0.10,   # WR only 72%, forecast std 5.2°F — half the standard cap
    }
    city_cap = _CITY_MAX_KELLY.get(getattr(sig, "city", ""), params.max_kelly_fraction)
    effective_max = min(params.max_kelly_fraction, city_cap)

    kelly_f = max(params.min_kelly_fraction, min(effective_max, kelly_f))
    return kelly_f * budget


def _cluster_exposure(
    open_positions: list[dict[str, Any]],
    bankroll: float,
) -> dict[str, float]:
    """Compute current USD exposure per cluster from open positions."""
    exposure: dict[str, float] = {}
    for pos in open_positions:
        cluster = get_cluster(pos.get("city", ""))
        if cluster:
            exposure[cluster] = exposure.get(cluster, 0.0) + pos.get("size_usd", 0.0)
    return exposure


def _strategy_is_live(
    strategy_name: str,
    conn: Optional[sqlite3.Connection] = None,
) -> bool:
    """Check whether a strategy is approved to execute live trades.

    value_entry is always live (hardcoded baseline). Other strategies are
    live only if promoted via the strategy_registry DB table (is_live=1).
    """
    if strategy_name == "value_entry":
        return True
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT is_live FROM strategy_registry WHERE name=?",
                (strategy_name,),
            ).fetchone()
            if row is not None:
                return bool(row[0])
        except Exception:
            pass  # table missing or query error → fall through to hardcoded
    return False
