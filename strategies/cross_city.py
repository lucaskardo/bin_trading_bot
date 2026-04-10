"""
CrossCity Shadow Strategy — trade forecast errors across correlated cities.

Hypothesis: Weather systems travel. When city A settles 5°F below its forecast,
correlated city B's forecast is likely wrong in the same direction — but the
market hasn't repriced yet.

Trigger:
  - A city settled with |error| > _MIN_SETTLEMENT_ERROR_F
  - A correlated city (r > _MIN_CORRELATION) has an open market
  - The cross-city signal produces edge after fees

Signal: trades the target city's market in the direction of the settled error.
Edge   = correlation * |settled_error_f| * _BASE_EDGE_PER_DEGREE

is_live = False: shadow mode until auto-promotion promotes it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any

from shared.params import Params, PARAMS
from shared.types import ModelForecast
from strategies.base import BaseStrategy, Signal
from core.forecaster import compute_fair_value
from strategies.value_entry import _build_consensus

log = logging.getLogger(__name__)

_MIN_SETTLEMENT_ERROR_F = 3.0    # °F error in settled city to trigger signal
_MIN_CORRELATION = 0.7           # minimum r to act on
_BASE_EDGE_PER_DEGREE = 0.01     # 1% edge per °F of correlated error
_MAX_EDGE = 0.25                 # cap edge so it stays in [0, 0.25]
_SETTLEMENT_LOOKBACK_DAYS = 2    # how far back to look for recent settlements


def _load_recent_settlements(conn, lookback_days: int = _SETTLEMENT_LOOKBACK_DAYS):
    """
    Returns list of dicts: {city, target_date, actual_high_f, predicted_high_f, error_f}
    for settlements in the last `lookback_days` days where error > _MIN_SETTLEMENT_ERROR_F.
    """
    if conn is None:
        return []
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=lookback_days)
    ).strftime("%Y-%m-%d")
    try:
        rows = conn.execute(
            """
            SELECT sc.city, sc.target_date, sc.actual_high_f,
                   AVG(f.predicted_high_f) AS predicted_high_f
            FROM settlement_cache sc
            JOIN forecasts f ON f.city = sc.city AND f.target_date = sc.target_date
            WHERE sc.target_date >= :cutoff
              AND sc.actual_high_f IS NOT NULL
            GROUP BY sc.city, sc.target_date
            HAVING predicted_high_f IS NOT NULL
            """,
            {"cutoff": cutoff},
        ).fetchall()
    except Exception as e:
        log.debug("[cross_city] _load_recent_settlements: %s", e)
        return []

    result = []
    for row in rows:
        if hasattr(row, "keys"):
            city, target_date, actual, predicted = (
                row["city"], row["target_date"], row["actual_high_f"], row["predicted_high_f"]
            )
        else:
            city, target_date, actual, predicted = row[0], row[1], row[2], row[3]
        if actual is None or predicted is None:
            continue
        error_f = float(actual) - float(predicted)
        if abs(error_f) >= _MIN_SETTLEMENT_ERROR_F:
            result.append({
                "city": city,
                "target_date": target_date,
                "actual_high_f": float(actual),
                "predicted_high_f": float(predicted),
                "error_f": error_f,  # positive = warmer than forecast
            })
    return result


def _load_correlations(conn) -> dict:
    """Returns {(city_a, city_b): correlation} from city_correlations or KnowledgeStore."""
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT city_a, city_b, correlation FROM city_correlations"
        ).fetchall()
        result = {}
        for row in rows:
            if hasattr(row, "keys"):
                a, b, r = row["city_a"], row["city_b"], row["correlation"]
            else:
                a, b, r = row[0], row[1], row[2]
            key = tuple(sorted([a, b]))
            result[key] = float(r) if r is not None else 0.2
        return result
    except Exception as e:
        log.debug("[cross_city] _load_correlations: %s", e)
        return {}


class CrossCityStrategy(BaseStrategy):
    """
    Shadow strategy: enter markets where a correlated city's recent settlement
    error indicates the market forecast is systematically wrong.
    """

    name = "cross_city"
    is_live = False
    version = "1.0.0"

    def generate_signals(
        self,
        markets: list[dict[str, Any]],
        forecasts: list[ModelForecast],
        params: Params = PARAMS,
        conn: Any = None,
    ) -> list[Signal]:
        settlements = _load_recent_settlements(conn)
        if not settlements:
            return []

        correlations = _load_correlations(conn)
        signals: list[Signal] = []

        for market in markets:
            target_city = market.get("city", "")
            target_date = market.get("target_date", "")
            ticker = market.get("ticker", "")
            market_price = market.get("market_price", 0.5)
            high_f = market.get("high_f")
            market_type = market.get("market_type", "high_temp")
            low_f = market.get("low_f")

            if not (target_city and target_date and high_f is not None):
                continue
            if not (0 < market_price < 1):
                continue

            # Find the strongest cross-city signal for this market
            best_edge = 0.0
            best_signal_info = None

            for settlement in settlements:
                settled_city = settlement["city"]
                if settled_city == target_city:
                    continue  # not cross-city

                corr_key = tuple(sorted([settled_city, target_city]))
                corr = correlations.get(corr_key, 0.0)
                if corr < _MIN_CORRELATION:
                    continue

                error_f = settlement["error_f"]
                # Edge = correlation * |error| * base_rate, capped
                raw_edge = min(corr * abs(error_f) * _BASE_EDGE_PER_DEGREE, _MAX_EDGE)
                if raw_edge <= params.min_executable_edge:
                    continue

                # Signal direction: if settled city was warmer than forecast,
                # target city is also likely warmer → bet YES (above threshold)
                signal_direction = "YES" if error_f > 0 else "NO"

                # Compute fair value for target city using current forecasts
                consensus_f, agreement, model_highs_f, n_models = _build_consensus(
                    forecasts, target_city, target_date
                )
                if consensus_f is None or n_models == 0:
                    continue

                base_fv, _, _, _ = compute_fair_value(
                    forecasts, target_city, target_date, market_type, high_f, low_f,
                    params, conn=conn,
                )
                if base_fv is None:
                    continue

                # Adjust fair value in the direction of the cross-city signal
                # A 3°F error with r=0.8 nudges fair_value by 0.8*3*0.01=0.024
                nudge = corr * abs(error_f) * _BASE_EDGE_PER_DEGREE
                if signal_direction == "YES":
                    adjusted_fv = min(0.99, base_fv + nudge)
                else:
                    adjusted_fv = max(0.01, base_fv - nudge)

                effective_edge = abs(adjusted_fv - market_price)
                if effective_edge > best_edge:
                    best_edge = effective_edge
                    best_signal_info = {
                        "settled_city": settled_city,
                        "settled_error_f": error_f,
                        "correlation": corr,
                        "consensus_f": consensus_f,
                        "adjusted_fv": adjusted_fv,
                        "signal_direction": signal_direction,
                        "agreement": agreement,
                        "model_highs_f": model_highs_f,
                        "n_models": n_models,
                    }

            if best_signal_info is None:
                continue

            sig = self._make_signal(
                market_id=market.get("id", ticker),
                ticker=ticker,
                source=market.get("exchange", "kalshi"),
                city=target_city,
                target_date=target_date,
                market_type=market.get("market_type", "high_temp"),
                high_f=high_f,
                low_f=market.get("low_f"),
                market_price=market_price,
                fair_value=best_signal_info["adjusted_fv"],
                executable_price=market_price,
                edge=best_signal_info["adjusted_fv"] - market_price,
                executable_edge=best_edge,
                effective_prob=best_signal_info["adjusted_fv"],
                effective_price=market_price,
                effective_edge=best_edge,
                confidence=best_signal_info["correlation"],
                consensus_f=best_signal_info["consensus_f"],
                agreement=best_signal_info["agreement"],
                n_models=best_signal_info["n_models"],
                model_temps_f=best_signal_info["model_highs_f"],
                side=best_signal_info["signal_direction"],
                subtitle=(
                    f"cross_city:{best_signal_info['settled_city']}"
                    f" error={best_signal_info['settled_error_f']:+.1f}°F"
                    f" r={best_signal_info['correlation']:.2f}"
                ),
            )
            signals.append(sig)

        return signals

    def manage_positions(
        self,
        open_positions: list[dict[str, Any]],
        forecasts: list[Any],
        params: Any,
    ) -> list[dict[str, Any]]:
        return []  # lifecycle.py handles exits

    def evaluate(self, recent_trades: list[dict[str, Any]]) -> dict[str, Any]:
        if not recent_trades:
            return {"sharpe": 0.0, "brier": 0.0, "win_rate": 0.0, "trade_count": 0}
        won = sum(1 for t in recent_trades if t.get("outcome") == "WON")
        return {
            "sharpe": 0.0,
            "brier": 0.0,
            "win_rate": won / len(recent_trades),
            "trade_count": len(recent_trades),
        }
