"""
Phase 1.4 — Position Lifecycle Engine.

State machine for position management:

  OPENED → HOLDING → EXITED_CONVERGENCE
                   → EXITED_STOP
                   → EXITED_PRE_SETTLEMENT
                   → WON
                   → LOST
         ↘ TAKE_PROFIT_PARTIAL → HOLDING

Per-cycle: check market price, get updated forecast, compute current edge,
apply exit rules, update position status, execute if exiting.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from risk.guards import (
    forecast_coverage_status as _forecast_coverage_status,
    is_forecast_stale as _is_forecast_stale_canonical,
    hours_to_settlement as _hours_to_settlement_canonical,
)
from shared.params import Params, PARAMS
from shared.types import ModelForecast
from execution.orderbook import get_exit_price


class PositionStatus(str, Enum):
    OPENED = "OPENED"
    HOLDING = "HOLDING"
    TAKE_PROFIT_PARTIAL = "TAKE_PROFIT_PARTIAL"
    EXITED_CONVERGENCE = "EXITED_CONVERGENCE"
    EXITED_STOP = "EXITED_STOP"
    EXITED_PRE_SETTLEMENT = "EXITED_PRE_SETTLEMENT"
    WON = "WON"
    LOST = "LOST"


# Terminal states — no further transitions possible
TERMINAL_STATES = {
    PositionStatus.EXITED_CONVERGENCE,
    PositionStatus.EXITED_STOP,
    PositionStatus.EXITED_PRE_SETTLEMENT,
    PositionStatus.WON,
    PositionStatus.LOST,
}

# Valid state transitions
TRANSITIONS: dict[PositionStatus, set[PositionStatus]] = {
    PositionStatus.OPENED: {
        PositionStatus.HOLDING,
        PositionStatus.EXITED_STOP,
    },
    PositionStatus.HOLDING: {
        PositionStatus.HOLDING,
        PositionStatus.TAKE_PROFIT_PARTIAL,
        PositionStatus.EXITED_CONVERGENCE,
        PositionStatus.EXITED_STOP,
        PositionStatus.EXITED_PRE_SETTLEMENT,
        PositionStatus.WON,
        PositionStatus.LOST,
    },
    PositionStatus.TAKE_PROFIT_PARTIAL: {
        PositionStatus.HOLDING,
        PositionStatus.EXITED_CONVERGENCE,
        PositionStatus.EXITED_STOP,
        PositionStatus.EXITED_PRE_SETTLEMENT,
        PositionStatus.WON,
        PositionStatus.LOST,
    },
}


@dataclass
class LifecycleAction:
    """An action produced by the lifecycle engine for a single position."""
    position_id: int
    current_status: PositionStatus
    next_status: PositionStatus
    reason: str
    should_execute: bool          # True = send exit order to exchange
    exit_price: Optional[float]   # price to exit at (None = market order)
    updated_at: str


def process_position(
    position: dict[str, Any],
    forecasts: list[ModelForecast],
    settlement_result: Optional[dict[str, Any]] = None,
    params: Optional[Params] = None,
    conn: Any = None,
    skip_stale_exit: bool = False,
) -> LifecycleAction:
    """
    Evaluate a single position and return the appropriate lifecycle action.

    Args:
        position:          Position dict from DB (must have id, status, city,
                           target_date, side, entry_price, current_price, high_f,
                           opened_at).
        forecasts:         Current model forecasts.
        settlement_result: If contract has settled, pass {"won": bool,
                           "actual_high_f": float}. None if still open.
        params:            Trading parameters.

    Returns:
        LifecycleAction describing the transition.
    """
    if params is None:
        params = PARAMS
    pos_id = position["id"]
    status = PositionStatus(position.get("status", PositionStatus.OPENED))
    now_str = datetime.now(timezone.utc).isoformat()

    # Already terminal — no further action
    if status in TERMINAL_STATES:
        return LifecycleAction(
            position_id=pos_id,
            current_status=status,
            next_status=status,
            reason="already_terminal",
            should_execute=False,
            exit_price=None,
            updated_at=now_str,
        )

    # --- Settlement check (takes priority) ---
    if settlement_result is not None:
        won = settlement_result.get("won", False)
        next_status = PositionStatus.WON if won else PositionStatus.LOST
        return LifecycleAction(
            position_id=pos_id,
            current_status=status,
            next_status=next_status,
            reason="settlement",
            should_execute=False,
            exit_price=None,
            updated_at=now_str,
        )

    city = position.get("city", "")
    target_date = position.get("target_date", "")
    side = position.get("side", "YES")
    entry_price = position.get("entry_price") or 0.5
    cp = position.get("current_price")
    if cp is None:
        return LifecycleAction(
            position_id=pos_id,
            current_status=status,
            next_status=PositionStatus.HOLDING,
            reason="no_current_price",
            should_execute=False,
            exit_price=None,
            updated_at=now_str,
        )
    current_price = cp
    net_exit_value = get_exit_price(current_price, side, params, exchange=position.get("exchange", "polymarket"))
    high_f = position.get("high_f")
    low_f = position.get("low_f")
    market_type = position.get("market_type", "above")

    # Promote OPENED → HOLDING on first cycle
    if status == PositionStatus.OPENED:
        return LifecycleAction(
            position_id=pos_id,
            current_status=status,
            next_status=PositionStatus.HOLDING,
            reason="position_opened",
            should_execute=False,
            exit_price=None,
            updated_at=now_str,
        )

    # --- Compute updated edge from latest forecasts ---
    updated_fair_value = _compute_fair_value(
        forecasts, city, target_date, high_f, params, market_type, low_f, conn=conn
    )

    # --- Exit Rule 1: Forecast coverage (check before trusting forecast values) ---
    # _is_forecast_stale returns True for both "missing" and "stale" states.
    # When True, call _forecast_coverage_status to distinguish:
    #   "missing" → HOLD (no_coverage_hold): no forecast for this city/date — likely
    #               beyond the 16-day horizon. Do NOT exit; hold until coverage returns.
    #   "stale"   → EXITED_STOP (stale_forecast): data is genuinely old, exit position.
    # skip_stale_exit=True suppresses both when the whole fetch failed (API outage).
    # NOTE: _is_forecast_stale is used as the outer gate so existing test mocks continue
    #       to work (patching execution.lifecycle._is_forecast_stale bypasses both paths).
    if not skip_stale_exit and _is_forecast_stale(forecasts, city, target_date, params.stale_forecast_hours):
        _coverage = _forecast_coverage_status(forecasts, city, target_date, params.stale_forecast_hours)
        if _coverage == "missing":
            # Only HOLD for future dates (beyond forecast horizon).
            # For past/settled dates with no forecasts, fall through to stale exit
            # so the position doesn't stay open indefinitely post-settlement.
            from datetime import date as _date
            try:
                _td_past = _date.fromisoformat(target_date) < _date.today()
            except (ValueError, TypeError):
                _td_past = False
            if not _td_past:
                import logging as _lc
                _lc.getLogger(__name__).warning(
                    "[lifecycle] no_coverage_hold: no forecasts for %s/%s "
                    "— holding position %s",
                    city, target_date, pos_id,
                )
                return LifecycleAction(
                    position_id=pos_id,
                    current_status=status,
                    next_status=status,  # stay in current state
                    reason="no_coverage_hold",
                    should_execute=False,
                    exit_price=None,
                    updated_at=now_str,
                )
            # Past date with no forecasts → fall through to stale exit below
        # "stale" (or unexpected value) → exit
        return LifecycleAction(
            position_id=pos_id,
            current_status=status,
            next_status=PositionStatus.EXITED_STOP,
            reason="stale_forecast",
            should_execute=True,
            exit_price=current_price,
            updated_at=now_str,
        )

    # --- Exit Rule 2: Forecast reversal (stop loss) ---
    # Threshold widens at longer leads where forecast noise is higher:
    #   >72h: -0.10 (3+ days out — normal forecast perturbations are large)
    #   >48h: -0.08 (2-3 days out)
    #   <=48h: -0.05 (base threshold, near settlement)
    if updated_fair_value is not None:
        _lead_h_r2 = _hours_to_settlement(target_date, city)
        if _lead_h_r2 is not None and _lead_h_r2 > 72:
            _reversal_threshold = -0.10
        elif _lead_h_r2 is not None and _lead_h_r2 > 48:
            _reversal_threshold = -0.08
        else:
            _reversal_threshold = -0.05
        if side == "YES":
            updated_edge = updated_fair_value - net_exit_value
        else:
            updated_edge = (1 - updated_fair_value) - net_exit_value
        if updated_edge < _reversal_threshold:
            return LifecycleAction(
                position_id=pos_id,
                current_status=status,
                next_status=PositionStatus.EXITED_STOP,
                reason="forecast_reversal",
                should_execute=True,
                exit_price=current_price,
                updated_at=now_str,
            )

    # --- Exit Rule 3: Cost-aware hold vs exit EV ---
    # hold_ev = probability of winning if we hold to settlement.
    # net_exit_value = what we'd receive per dollar if we exit now (after fees+slippage).
    # Exit when holding no longer beats selling: hold_ev <= net_exit_value.
    if updated_fair_value is not None:
        hold_ev = updated_fair_value if side == "YES" else (1 - updated_fair_value)
        if hold_ev <= net_exit_value:
            return LifecycleAction(
                position_id=pos_id,
                current_status=status,
                next_status=PositionStatus.EXITED_CONVERGENCE,
                reason="exit_ev_negative",
                should_execute=True,
                exit_price=current_price,
                updated_at=now_str,
            )

    # --- Exit Rule 4: Pre-settlement thin edge ---
    # Only fires in the window BEFORE settlement (0 <= hours_left < 4).
    # Post-settlement (negative hours_left) falls through to Exit Rule 5 cleanup.
    # Disabled in paper mode (pre_settlement_exit_enabled=False) so positions reach
    # WON/LOST settlement rather than being prematurely kicked with EXITED_PRE_SETTLEMENT.
    hours_left = _hours_to_settlement(target_date, city)
    if params.pre_settlement_exit_enabled and hours_left is not None and 0 <= hours_left < 4:
        unrealized = net_exit_value - entry_price
        if unrealized < 0.03:
            return LifecycleAction(
                position_id=pos_id,
                current_status=status,
                next_status=PositionStatus.EXITED_PRE_SETTLEMENT,
                reason="pre_settlement_thin_edge",
                should_execute=True,
                exit_price=current_price,
                updated_at=now_str,
            )

    # --- Exit Rule 5: Max hold time (cleanup only for post-settlement stragglers) ---
    # Only fires when settlement has already passed (hours_left <= 0 or unknown).
    # Pre-settlement positions must reach their target_date so we accumulate WON/LOST
    # outcomes for model validation.  The convergence and forecast-reversal rules above
    # still exit early when there is a genuine reason; this rule is a last-resort cleanup
    # for positions that somehow survived past their settlement date without settling.
    _settlement_passed = hours_left is None or hours_left <= 0
    if _settlement_passed:
        _max_hold_hours = params.max_hold_hours
        if conn is not None:
            try:
                _decay_row = conn.execute(
                    "SELECT optimal_exit_hours FROM edge_decay_params WHERE lead_bucket='global'"
                ).fetchone()
                if _decay_row is not None:
                    _optimal = float(_decay_row[0])
                    if 6.0 <= _optimal <= 168.0:
                        _max_hold_hours = _optimal
            except Exception as _exc:
                import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

        opened_at_str = position.get("opened_at")
        if opened_at_str:
            try:
                opened_at = datetime.fromisoformat(opened_at_str)
                hold_hours = (datetime.now(timezone.utc) - opened_at).total_seconds() / 3600.0
                if hold_hours > _max_hold_hours:
                    return LifecycleAction(
                        position_id=pos_id,
                        current_status=status,
                        next_status=PositionStatus.EXITED_STOP,
                        reason="max_hold_time",
                        should_execute=True,
                        exit_price=current_price,
                        updated_at=now_str,
                    )
            except Exception as _exc:
                import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    # --- Hold ---
    return LifecycleAction(
        position_id=pos_id,
        current_status=status,
        next_status=PositionStatus.HOLDING,
        reason="holding",
        should_execute=False,
        exit_price=None,
        updated_at=now_str,
    )


def run_lifecycle_cycle(
    open_positions: list[dict[str, Any]],
    forecasts: list[ModelForecast],
    settlement_results: Optional[dict[int, dict[str, Any]]] = None,
    params: Optional[Params] = None,
    conn: Any = None,
    skip_stale_exit: bool = False,
) -> list[LifecycleAction]:
    """
    Process all open positions in one cycle.

    Args:
        open_positions:    All non-terminal positions from DB.
        forecasts:         Latest model forecasts.
        settlement_results: Map of position_id → settlement result dict.
        params:            Trading parameters.
        conn:              SQLite connection for bias correction.
        skip_stale_exit:   When True, suppress stale-forecast exits (use when
                           the entire forecast fetch returned zero results this
                           cycle — API failure — to avoid mass exits).

    Returns:
        List of LifecycleAction, one per position.
    """
    if params is None:
        params = PARAMS
    results: list[LifecycleAction] = []
    sr = settlement_results or {}

    for pos in open_positions:
        settlement = sr.get(pos.get("id"))
        action = process_position(pos, forecasts, settlement, params, conn=conn,
                                  skip_stale_exit=skip_stale_exit)
        results.append(action)

    return results


def is_valid_transition(from_status: PositionStatus, to_status: PositionStatus) -> bool:
    """Return True if the state transition is allowed."""
    if from_status == to_status:
        return True  # self-transition (hold) always valid
    allowed = TRANSITIONS.get(from_status, set())
    return to_status in allowed


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _compute_fair_value(
    forecasts: list[ModelForecast],
    city: str,
    target_date: str,
    high_f: Optional[float],
    params: Params,
    market_type: str = "above",
    low_f: Optional[float] = None,
    conn: Any = None,
) -> Optional[float]:
    from core.forecaster import compute_fair_value
    fair_value, _, _, _ = compute_fair_value(
        forecasts, city, target_date, market_type, high_f, low_f, params,
        conn=conn, use_mc=False,
    )
    return fair_value


def _is_forecast_stale(
    forecasts: list[ModelForecast],
    city: str,
    target_date: str,
    max_hours: float,
) -> bool:
    """Delegate to canonical implementation in risk.guards."""
    return _is_forecast_stale_canonical(forecasts, city, target_date, max_hours)


# CITY_TIMEZONE kept for backward compatibility — use risk.guards._CITY_TIMEZONE for new code
CITY_TIMEZONE: dict[str, str] = {
    "NYC": "America/New_York",
    "BOS": "America/New_York",
    "DC": "America/New_York",
    "MIA": "America/New_York",
    "ATL": "America/New_York",
    "PHI": "America/New_York",
    "TOR": "America/Toronto",
    "CHI": "America/Chicago",
    "DAL": "America/Chicago",
    "HOU": "America/Chicago",
    "AUS": "America/Chicago",
    "DEN": "America/Denver",
    "PHX": "America/Phoenix",
    "LA": "America/Los_Angeles",
    "SF": "America/Los_Angeles",
    "SEA": "America/Los_Angeles",
    "LON": "Europe/London",
    "PAR": "Europe/Paris",
    "MUN": "Europe/Berlin",
    "SEO": "Asia/Seoul",
    "TYO": "Asia/Tokyo",
    "HKG": "Asia/Hong_Kong",
    "SHA": "Asia/Shanghai",
    "TPE": "Asia/Taipei",
    "BEJ": "Asia/Shanghai",
    "CQG": "Asia/Shanghai",
    "SZX": "Asia/Shanghai",
    "WUH": "Asia/Shanghai",
    "AKL": "Pacific/Auckland",
    "WEL": "Pacific/Auckland",
    "BUE": "America/Argentina/Buenos_Aires",
    "SAO": "America/Sao_Paulo",
}


def _hours_to_settlement(target_date: str, city: str = "") -> Optional[float]:
    """Delegate to canonical DST-aware implementation in risk.guards."""
    return _hours_to_settlement_canonical(target_date, city)
