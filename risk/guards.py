"""
Phase 4.1 — Risk Guards.

Hard safety checks that can HALT trading or reject individual trades.
All guards raise typed exceptions so callers can handle them explicitly.

Guards:
  check_stale_forecast()    — HALT if best available forecast is too old
  check_cluster_exposure()  — REJECT trade if cluster cap would be breached
  check_daily_loss_limit()  — HALT if today's loss exceeds the daily limit
  check_portfolio_var_limit() — REJECT trade if proxy VaR95 would be breached
"""

from __future__ import annotations

import math

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

from shared.params import Params, PARAMS, get_cluster
from shared.portfolio import compute_portfolio_value
from shared.types import ModelForecast


# --------------------------------------------------------------------------- #
# Exception hierarchy
# --------------------------------------------------------------------------- #

class RiskViolation(Exception):
    """Base class for all risk guard violations."""


class StaleDataHalt(RiskViolation):
    """Raised when forecast data is too stale to trade safely."""


class ClusterCapExceeded(RiskViolation):
    """Raised when a new trade would breach the cluster exposure cap."""


class DailyLossHalt(RiskViolation):
    """Raised when daily loss limit has been reached."""


class CityLimitExceeded(RiskViolation):
    """Raised when per-city position limit would be breached."""


class PortfolioVaRExceeded(RiskViolation):
    """Raised when proxy portfolio VaR95 would be breached."""


# --------------------------------------------------------------------------- #
# Design decisions — forecast coverage model (2026-04-06)                      #
# --------------------------------------------------------------------------- #
#
# THREE-STATE COVERAGE: forecast_coverage_status() → "fresh" | "stale" | "missing"
#
#   "missing" : No relevant forecast exists for (city, target_date).
#               Lifecycle → HOLD (reason="no_coverage_hold"). Never exits.
#               Entry strategies → reject (reason="no_forecast_coverage").
#
#   "stale"   : Relevant forecasts exist but all are older than max_hours.
#               Lifecycle → EXITED_STOP (reason="stale_forecast").
#               Entry strategies → reject (reason="forecast_too_old_at_entry").
#
#   "fresh"   : At least one forecast within max_hours. Normal evaluation.
#
# CANONICAL FRESHNESS FIELD: publish_time (when the model run was published),
#   with fetched_at as fallback when publish_time is empty.
#   Rationale: answers "how old is the model data" not "when did we last poll."
#   fetched_at was frozen by INSERT OR IGNORE until Phase 3f (fixed in weather.py).
#
# BACKWARD COMPAT: is_forecast_stale() and check_stale_forecast() remain as
#   thin delegates to forecast_coverage_status(). All callers continue to work.
#

def _effective_stale_hours(max_hours: float) -> float:
    """
    Floor the stale threshold to match loop cadence.

    Why:
    - A 900s loop already introduces ~15m between cycles.
    - Cycle runtime + provider publish cadence add more delay.
    - A stale threshold tighter than the loop cadence itself can force
      unnecessary stale exits even when forecasts are reasonably fresh.

    Rule:
      effective_max_hours = max(configured_max_hours,
                                ceil(POLL_INTERVAL_S/60)/60 + 0.25)

    Examples:
      900s -> 0.50h floor (30m)
      300s -> 0.333...h floor (20m)
    """
    try:
        poll_s = int(os.environ.get("POLL_INTERVAL_S", "900"))
    except Exception:
        poll_s = 900
    cadence_hours = math.ceil(poll_s / 60.0) / 60.0
    return max(float(max_hours), cadence_hours + 0.25)


# --------------------------------------------------------------------------- #
# Guard 1: Stale Forecast — three-state coverage helper + backward-compat wrappers
# --------------------------------------------------------------------------- #

def forecast_coverage_status(
    forecasts: list[ModelForecast],
    city: str,
    target_date: str,
    max_hours: float,
) -> Literal["fresh", "stale", "missing"]:
    """Return three-state coverage for (city, target_date).

    Canonical implementation — all staleness decisions flow through here.
    Canonical freshness field: publish_time (with fetched_at as fallback).

    Returns:
        "missing" — no forecast exists for this city/date (different from stale!)
        "stale"   — forecasts exist but all are older than max_hours
        "fresh"   — at least one forecast within max_hours
    """
    max_hours = _effective_stale_hours(max_hours)
    relevant = [
        f for f in forecasts
        if f.city == city and f.target_date == target_date
        and (f.publish_time or f.fetched_at)
    ]
    if not relevant:
        return "missing"

    now = datetime.now(timezone.utc)
    for f in relevant:
        freshness_str = (f.publish_time if f.publish_time else None) or f.fetched_at
        if not freshness_str:
            continue
        try:
            freshness = datetime.fromisoformat(freshness_str)
            if freshness.tzinfo is None:
                freshness = freshness.replace(tzinfo=timezone.utc)
            age_hours = (now - freshness).total_seconds() / 3600
            if age_hours <= max_hours:
                return "fresh"
        except (ValueError, TypeError):
            continue
    return "stale"


def check_stale_forecast(
    forecasts: list[ModelForecast],
    city: str,
    target_date: str,
    params: Params = PARAMS,
) -> None:
    """Raise StaleDataHalt if coverage is missing or stale.

    Delegates to forecast_coverage_status() — single source of truth.

    Raises:
        StaleDataHalt: if coverage is "missing" or "stale".
    """
    status = forecast_coverage_status(forecasts, city, target_date, params.stale_forecast_hours)
    if status == "missing":
        raise StaleDataHalt(
            f"No forecasts available for {city}/{target_date}. Trading halted."
        )
    if status == "stale":
        raise StaleDataHalt(
            f"All forecasts for {city}/{target_date} are stale "
            f"(limit={params.stale_forecast_hours}h). Trading halted."
        )


def is_forecast_fresh(
    forecasts: list[ModelForecast],
    city: str,
    target_date: str,
    params: Params = PARAMS,
) -> bool:
    """Non-raising version of check_stale_forecast."""
    try:
        check_stale_forecast(forecasts, city, target_date, params)
        return True
    except StaleDataHalt:
        return False


# --------------------------------------------------------------------------- #
# Guard 2: Cluster Exposure
# --------------------------------------------------------------------------- #

def check_cluster_exposure(
    city: str,
    proposed_size_usd: float,
    open_positions: list[dict[str, Any]],
    bankroll: float,
    params: Params = PARAMS,
) -> None:
    """
    Raise ClusterCapExceeded if adding proposed_size_usd to the cluster
    containing *city* would breach params.max_cluster_exposure_pct.

    Args:
        city:             City of the proposed trade.
        proposed_size_usd: Size of the proposed trade in USD.
        open_positions:   All current open positions.
        bankroll:         Remaining cash (committed capital derived from open_positions).
        params:           Parameters.

    Raises:
        ClusterCapExceeded: if the cap would be breached.
    """
    cluster = get_cluster(city, params)
    if cluster is None:
        return  # unknown cluster — no cap to enforce

    current_exposure = sum(
        pos.get("size_usd", 0.0)
        for pos in open_positions
        if get_cluster(pos.get("city", ""), params) == cluster
    )

    # Use total portfolio value (cash + committed) so the cap doesn't tighten
    # as capital is deployed into positions.
    portfolio_value = compute_portfolio_value(bankroll, open_positions)
    cap_usd = params.max_cluster_exposure_pct * portfolio_value
    if current_exposure + proposed_size_usd > cap_usd:
        raise ClusterCapExceeded(
            f"Cluster '{cluster}' exposure would be "
            f"${current_exposure + proposed_size_usd:.2f} "
            f"(cap=${cap_usd:.2f}, bankroll=${bankroll:.2f}). "
            f"Trade for {city} rejected."
        )


def check_city_limit(
    city: str,
    open_positions: list[dict[str, Any]],
    params: Params = PARAMS,
) -> None:
    """
    Raise CityLimitExceeded if adding another position in *city* would
    exceed params.max_positions_per_city.

    Raises:
        CityLimitExceeded
    """
    city_count = sum(1 for p in open_positions if p.get("city") == city)
    if city_count >= params.max_positions_per_city:
        raise CityLimitExceeded(
            f"Already have {city_count} open position(s) in {city} "
            f"(limit={params.max_positions_per_city})."
        )




def check_city_exposure(
    city: str,
    proposed_size_usd: float,
    open_positions: list[dict[str, Any]],
    bankroll: float,
    params: Params = PARAMS,
) -> None:
    """Raise if gross city exposure would breach max_city_exposure_pct."""
    current_exposure = sum(float(p.get("size_usd", 0.0) or 0.0) for p in open_positions if p.get("city") == city)
    portfolio_value = compute_portfolio_value(bankroll, open_positions)
    cap_usd = params.max_city_exposure_pct * portfolio_value
    if current_exposure + proposed_size_usd > cap_usd:
        raise CityLimitExceeded(
            f"City '{city}' gross exposure would be ${current_exposure + proposed_size_usd:.2f} "
            f"(cap=${cap_usd:.2f}, bankroll=${bankroll:.2f}). Trade rejected."
        )


def _market_temp_sign(market_type: str) -> float:
    m = (market_type or "above").lower()
    if m == "below":
        return -1.0
    if m == "band":
        return 0.5
    return 1.0


def _position_temp_delta(position: dict[str, Any]) -> float:
    """Proxy PnL sensitivity to a 1-sigma temperature shock in USD.

    This is intentionally conservative and lightweight rather than a full derivative model.
    """
    size_usd = float(position.get("size_usd", 0.0) or 0.0)
    side_sign = 1.0 if (position.get("side") or "YES").upper() == "YES" else -1.0
    market_sign = _market_temp_sign(position.get("market_type") or "above")
    # Scale notional to a proxy daily shock; avoids treating full notional as 1F delta.
    return 0.20 * size_usd * side_sign * market_sign


_CORR_MIN_SAMPLE_SIZE = 30  # minimum DB samples to trust DB correlation over static


def _pairwise_temp_corr(
    a: dict[str, Any],
    b: dict[str, Any],
    params: Params = PARAMS,
    conn: Optional[sqlite3.Connection] = None,
) -> float:
    city_a = a.get("city", "")
    city_b = b.get("city", "")
    if city_a and city_a == city_b:
        return params.same_city_corr

    # Try DB-computed correlation when connection provided and sample size sufficient
    if conn and city_a and city_b:
        try:
            row = conn.execute(
                "SELECT correlation, sample_size FROM correlation_matrix "
                "WHERE (city_a=? AND city_b=?) OR (city_a=? AND city_b=?)",
                (city_a, city_b, city_b, city_a),
            ).fetchone()
            if row and row[1] >= _CORR_MIN_SAMPLE_SIZE:
                return float(row[0])
        except Exception:
            pass

    cluster_a = get_cluster(city_a, params)
    cluster_b = get_cluster(city_b, params)
    if cluster_a and cluster_a == cluster_b:
        return params.same_cluster_corr
    return params.cross_cluster_corr


def estimate_portfolio_var95(
    open_positions: list[dict[str, Any]],
    bankroll: float,
    proposed_position: Optional[dict[str, Any]] = None,
    params: Params = PARAMS,
    conn: Optional[sqlite3.Connection] = None,
) -> float:
    """Estimate a lightweight 95% one-day VaR in USD using proxy payoff deltas and city correlations."""
    items = [dict(p) for p in open_positions]
    if proposed_position is not None:
        items.append(dict(proposed_position))
    if not items or bankroll <= 0:
        return 0.0

    deltas = [_position_temp_delta(p) for p in items]
    variance = 0.0
    for i, a in enumerate(items):
        for j, b in enumerate(items):
            corr = 1.0 if i == j else _pairwise_temp_corr(a, b, params, conn=conn)
            variance += deltas[i] * deltas[j] * corr
    variance = max(0.0, variance)
    return 1.65 * (variance ** 0.5)


def check_portfolio_var_limit(
    open_positions: list[dict[str, Any]],
    bankroll: float,
    proposed_position: Optional[dict[str, Any]] = None,
    params: Params = PARAMS,
    conn: Optional[sqlite3.Connection] = None,
) -> float:
    """Raise PortfolioVaRExceeded if proxy portfolio VaR95 exceeds configured bankroll fraction."""
    portfolio_value = compute_portfolio_value(bankroll, open_positions)
    var95_usd = estimate_portfolio_var95(open_positions, portfolio_value, proposed_position, params, conn=conn)
    cap_usd = params.max_portfolio_var95_pct * portfolio_value
    if var95_usd > cap_usd:
        raise PortfolioVaRExceeded(
            f"Proxy portfolio VaR95 would be ${var95_usd:.2f} "
            f"(cap=${cap_usd:.2f}, bankroll=${bankroll:.2f}). Trade rejected."
        )
    return var95_usd

# --------------------------------------------------------------------------- #
# Guard 3: Daily Loss Limit
# --------------------------------------------------------------------------- #

_DEFAULT_MAX_DAILY_LOSS_PCT = 0.05   # 5% of bankroll

def check_daily_loss_limit(
    conn: sqlite3.Connection,
    open_positions: list[dict[str, Any]],
    bankroll: float,
    max_loss_pct: float = _DEFAULT_MAX_DAILY_LOSS_PCT,
) -> None:
    """
    Raise DailyLossHalt if today's realised + unrealised loss exceeds the limit.

    Args:
        conn:            SQLite connection (reads daily_pnl).
        open_positions:  Open positions for unrealised mark-to-market.
        bankroll:        Current bankroll.
        max_loss_pct:    Max fraction of bankroll that can be lost today.

    Raises:
        DailyLossHalt
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT realized_pnl FROM daily_pnl WHERE date=?", (today,)
    ).fetchone()

    realized_loss = -float(row["realized_pnl"]) if row and row["realized_pnl"] < 0 else 0.0

    # Mark-to-market on open positions
    unrealized_loss = 0.0
    for pos in open_positions:
        entry = pos.get("entry_price", 0.0) or 0.0
        cp = pos.get("current_price")
        current = cp if cp is not None else entry
        size = pos.get("size_usd", 0.0)
        side = pos.get("side", "YES")
        contracts = size / max(entry, 0.01)
        if side == "YES":
            mtm = contracts * (current - entry)
        else:
            current_no = 1.0 - current
            mtm = contracts * (current_no - entry)
        if mtm < 0:
            unrealized_loss += abs(mtm)

    total_loss = realized_loss + unrealized_loss
    import os as _os
    daily_limit_env = _os.environ.get("DAILY_LOSS_LIMIT")
    if daily_limit_env is not None:
        limit_usd = float(daily_limit_env)
    else:
        limit_usd = max_loss_pct * bankroll

    if total_loss >= limit_usd:
        raise DailyLossHalt(
            f"Daily loss limit reached: realised=${realized_loss:.2f} + "
            f"unrealised=${unrealized_loss:.2f} = ${total_loss:.2f} "
            f">= limit ${limit_usd:.2f} ({max_loss_pct*100:.0f}% of ${bankroll:.2f}). "
            f"Trading halted for the day."
        )


# --------------------------------------------------------------------------- #
# Canonical forecast-staleness and settlement-timing helpers                   #
# --------------------------------------------------------------------------- #

def is_forecast_stale(
    forecasts: list[ModelForecast],
    city: str,
    target_date: str,
    max_hours: float,
) -> bool:
    """Return True when forecast coverage is NOT fresh (missing OR stale).

    Thin delegate to forecast_coverage_status() for backward compatibility.
    "missing" and "stale" both return True; "fresh" returns False.
    """
    return forecast_coverage_status(forecasts, city, target_date, max_hours) != "fresh"


# DST-aware city timezone map (used by hours_to_settlement)
_CITY_TIMEZONE: dict[str, str] = {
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


def hours_to_settlement(target_date: str, city: str = "") -> Optional[float]:
    """Hours until settlement using DST-aware local-time EOD for the city.

    Canonical implementation — import this from risk.guards in all callers.
    Kalshi weather contracts settle on the local daily high (full local calendar day).
    """
    try:
        from zoneinfo import ZoneInfo

        tz_name = _CITY_TIMEZONE.get(city)
        if tz_name:
            tz = ZoneInfo(tz_name)
            parts = [int(p) for p in target_date.split("-")]
            local_eod = datetime(parts[0], parts[1], parts[2], 23, 59, 59, tzinfo=tz)
            settlement_utc = local_eod.astimezone(timezone.utc)
        else:
            # Unknown city: treat as UTC
            settlement_utc = datetime.fromisoformat(f"{target_date}T23:59:59+00:00")

        return (settlement_utc - datetime.now(timezone.utc)).total_seconds() / 3600
    except (ValueError, KeyError, ImportError):
        return None


def get_daily_loss(
    conn: sqlite3.Connection,
    open_positions: list[dict[str, Any]],
) -> dict[str, float]:
    """
    Return current daily loss breakdown without raising.
    Returns {realized_loss, unrealized_loss, total_loss}.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT realized_pnl FROM daily_pnl WHERE date=?", (today,)
    ).fetchone()
    realized_loss = -float(row["realized_pnl"]) if row and row["realized_pnl"] < 0 else 0.0

    unrealized_loss = 0.0
    for pos in open_positions:
        entry = pos.get("entry_price", 0.0) or 0.0
        cp = pos.get("current_price")
        current = cp if cp is not None else entry
        size = pos.get("size_usd", 0.0)
        side = pos.get("side", "YES")
        contracts = size / max(entry, 0.01)
        if side == "YES":
            mtm = contracts * (current - entry)
        else:
            current_no = 1.0 - current
            mtm = contracts * (current_no - entry)
        if mtm < 0:
            unrealized_loss += abs(mtm)

    return {
        "realized_loss": realized_loss,
        "unrealized_loss": unrealized_loss,
        "total_loss": realized_loss + unrealized_loss,
    }
