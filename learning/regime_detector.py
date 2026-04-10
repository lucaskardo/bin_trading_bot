"""
WeatherRegimeDetector — classifies current forecast conditions and returns
parameter overrides for the trading cycle.

Regimes are determined by analysing the last 7 days of:
  - Model spread  : average std-dev across models per forecast
  - Forecast error: average |predicted - actual| from accuracy_stats

Regime thresholds
-----------------
STABLE       spread < 2°F  AND  error < 2°F   → tighter bracket, more trades
TRANSITIONAL spread 2-5°F  OR   error 2-4°F   → current defaults (no override)
VOLATILE     spread > 5°F  OR   error > 4°F   → higher min_edge, lower Kelly,
                                                  exclude weakest cities

The detector NEVER mutates the PARAMS singleton.  It returns a plain dict of
field-name → value overrides that brain.py applies via dataclasses.replace().
"""
from __future__ import annotations

import logging
import statistics
from dataclasses import fields as dc_fields
from datetime import datetime, timezone, timedelta
from enum import Enum
from typing import Any, Dict, Optional

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------- #
# Regime enum                                                             #
# ---------------------------------------------------------------------- #


class Regime(str, Enum):
    STABLE = "STABLE"
    TRANSITIONAL = "TRANSITIONAL"
    VOLATILE = "VOLATILE"


# Spread / error thresholds (°F)
_STABLE_SPREAD_MAX = 2.0
_STABLE_ERROR_MAX = 2.0
_VOLATILE_SPREAD_MIN = 5.0
_VOLATILE_ERROR_MIN = 4.0

# How many days of history to use
_LOOKBACK_DAYS = 7

# ---------------------------------------------------------------------- #
# Param adjustments per regime                                            #
# ---------------------------------------------------------------------- #

_STABLE_OVERRIDES: Dict[str, Any] = {
    # Tighter bracket → more markets qualify → more trade opportunities
    "bracket_distance_min_f": 1.5,
    # Slightly lower minimum edge needed in calm weather
    "min_executable_edge": 0.04,
}

_TRANSITIONAL_OVERRIDES: Dict[str, Any] = {}  # defaults are already calibrated for this regime

_VOLATILE_OVERRIDES: Dict[str, Any] = {
    # Demand more edge to compensate for noisy forecasts
    "min_executable_edge": 0.08,
    # Reduce Kelly to limit exposure when models disagree
    "max_kelly_fraction": 0.08,
    # Tighten bracket: only trade when consensus is clearly away from threshold
    "bracket_distance_min_f": 3.0,
}

_OVERRIDES_BY_REGIME: Dict[Regime, Dict[str, Any]] = {
    Regime.STABLE: _STABLE_OVERRIDES,
    Regime.TRANSITIONAL: _TRANSITIONAL_OVERRIDES,
    Regime.VOLATILE: _VOLATILE_OVERRIDES,
}


# ---------------------------------------------------------------------- #
# Cities ranked by historical MAE (used to exclude weakest in VOLATILE)  #
# These are static fallbacks; the detector will supplement with live data #
# ---------------------------------------------------------------------- #

_WEAKEST_CITIES_FALLBACK = {"CQG", "WUH", "SZX"}


# ---------------------------------------------------------------------- #
# Public API                                                              #
# ---------------------------------------------------------------------- #


class WeatherRegimeDetector:
    """
    Detects the current weather regime from recent DB data and produces
    a dict of parameter overrides safe to pass to dataclasses.replace().

    Usage::

        detector = WeatherRegimeDetector(conn)
        regime, overrides = detector.detect()
        params = dataclasses.replace(PARAMS, **overrides)
    """

    def __init__(self, conn):
        self._conn = conn

    # ------------------------------------------------------------------ #
    # Main entry point                                                     #
    # ------------------------------------------------------------------ #

    def detect(self) -> tuple[Regime, Dict[str, Any]]:
        """
        Returns (regime, param_overrides).

        param_overrides is always a valid subset of Params field names so
        that callers can safely do::

            params = dataclasses.replace(base_params, **overrides)
        """
        avg_spread, avg_error = self._compute_metrics()
        regime = self._classify(avg_spread, avg_error)
        overrides = dict(_OVERRIDES_BY_REGIME[regime])  # copy, never mutate module-level

        if regime == Regime.VOLATILE:
            weak = self._weakest_cities()
            if weak:
                overrides["underperforming_cities_exclude"] = weak

        log.info(
            "[regime_detector] regime=%s avg_spread=%.2f°F avg_error=%.2f°F overrides=%s",
            regime.value,
            avg_spread if avg_spread is not None else float("nan"),
            avg_error if avg_error is not None else float("nan"),
            list(overrides.keys()),
        )
        return regime, overrides

    # ------------------------------------------------------------------ #
    # Metric computation                                                   #
    # ------------------------------------------------------------------ #

    def _compute_metrics(self) -> tuple[Optional[float], Optional[float]]:
        """
        Returns (avg_model_spread_f, avg_forecast_error_f).

        avg_model_spread: average per-day std-dev across model forecasts
                          (measures model disagreement / uncertainty)

        avg_forecast_error: average |predicted - actual| from accuracy_stats
                            (measures recent realised forecast accuracy)

        Both may be None if insufficient data exists.
        """
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=_LOOKBACK_DAYS)
        ).strftime("%Y-%m-%d")

        avg_spread = self._compute_avg_spread(cutoff)
        avg_error = self._compute_avg_error(cutoff)
        return avg_spread, avg_error

    def _compute_avg_spread(self, cutoff: str) -> Optional[float]:
        """
        Average std-dev of predicted_high_f across models for the same
        (city, target_date) in the last _LOOKBACK_DAYS days.
        """
        try:
            rows = self._conn.execute(
                """
                SELECT city, target_date,
                       COUNT(*) as n_models,
                       AVG(predicted_high_f) as mean_f,
                       -- hand-rolled population std-dev using AVG(x^2) - AVG(x)^2
                       AVG(predicted_high_f * predicted_high_f) -
                           AVG(predicted_high_f) * AVG(predicted_high_f) as var_f
                FROM forecasts
                WHERE target_date >= :cutoff
                GROUP BY city, target_date
                HAVING n_models >= 2
                """,
                {"cutoff": cutoff},
            ).fetchall()
        except Exception as e:
            log.debug("[regime_detector] _compute_avg_spread failed: %s", e)
            return None

        if not rows:
            return None

        stdevs = []
        for row in rows:
            var_f = row[4] if not isinstance(row, dict) else row["var_f"]
            if var_f is not None and var_f > 0:
                stdevs.append(var_f ** 0.5)
            else:
                stdevs.append(0.0)

        return statistics.mean(stdevs) if stdevs else None

    def _compute_avg_error(self, cutoff: str) -> Optional[float]:
        """
        Average |predicted - actual| from accuracy_stats for recent days.

        accuracy_stats schema:
            city TEXT, model TEXT, predicted REAL, actual REAL
        (raw rows — each row is one observation, as per KnowledgeStore usage)
        """
        try:
            rows = self._conn.execute(
                """
                SELECT ABS(predicted - actual) as abs_error
                FROM accuracy_stats
                WHERE rowid IN (
                    SELECT rowid FROM accuracy_stats
                    ORDER BY rowid DESC
                    LIMIT 5000
                )
                """,
            ).fetchall()
        except Exception as e:
            log.debug("[regime_detector] _compute_avg_error (raw) failed: %s", e)
            # Fallback: try the pre-aggregated forecast_error_stats table
            return self._compute_avg_error_from_stats(cutoff)

        if not rows:
            return self._compute_avg_error_from_stats(cutoff)

        errors = []
        for row in rows:
            val = row[0] if not isinstance(row, dict) else row["abs_error"]
            if val is not None:
                errors.append(float(val))

        return statistics.mean(errors) if errors else self._compute_avg_error_from_stats(cutoff)

    def _compute_avg_error_from_stats(self, cutoff: str) -> Optional[float]:
        """Fallback: read from forecast_error_stats (pre-aggregated MAE)."""
        try:
            rows = self._conn.execute(
                """
                SELECT mean_error_f, n
                FROM forecast_error_stats
                WHERE mean_error_f IS NOT NULL
                ORDER BY rowid DESC
                LIMIT 200
                """,
            ).fetchall()
        except Exception as e:
            log.debug("[regime_detector] _compute_avg_error_from_stats failed: %s", e)
            return None

        if not rows:
            return None

        total_n = 0
        weighted_sum = 0.0
        for row in rows:
            mae = row[0] if not isinstance(row, dict) else row["mean_error_f"]
            n = row[1] if not isinstance(row, dict) else row["n"]
            if mae is not None and n:
                weighted_sum += abs(float(mae)) * int(n)
                total_n += int(n)

        return (weighted_sum / total_n) if total_n > 0 else None

    # ------------------------------------------------------------------ #
    # Classification                                                       #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _classify(
        avg_spread: Optional[float],
        avg_error: Optional[float],
    ) -> Regime:
        """
        Apply threshold rules.  When data is insufficient (None), default
        to TRANSITIONAL so we neither over-trade nor under-trade.
        """
        if avg_spread is None and avg_error is None:
            return Regime.TRANSITIONAL

        spread = avg_spread if avg_spread is not None else 0.0
        error = avg_error if avg_error is not None else 0.0

        # VOLATILE: either spread or error exceeds the high threshold
        if spread >= _VOLATILE_SPREAD_MIN or error >= _VOLATILE_ERROR_MIN:
            return Regime.VOLATILE

        # STABLE: both spread and error are below the low threshold
        if spread < _STABLE_SPREAD_MAX and error < _STABLE_ERROR_MAX:
            return Regime.STABLE

        # Anything in between is TRANSITIONAL
        return Regime.TRANSITIONAL

    # ------------------------------------------------------------------ #
    # Weakest cities (for VOLATILE exclusion)                              #
    # ------------------------------------------------------------------ #

    def _weakest_cities(self) -> set:
        """
        Return the set of cities with the highest average forecast MAE.
        Falls back to the static list when no live data is available.
        """
        try:
            rows = self._conn.execute(
                """
                SELECT city, AVG(ABS(predicted - actual)) as mae, COUNT(*) as n
                FROM accuracy_stats
                GROUP BY city
                HAVING n >= 5
                ORDER BY mae DESC
                LIMIT 5
                """
            ).fetchall()
        except Exception as e:
            log.debug("[regime_detector] _weakest_cities failed: %s", e)
            return set(_WEAKEST_CITIES_FALLBACK)

        if not rows:
            return set(_WEAKEST_CITIES_FALLBACK)

        weak = set()
        for row in rows:
            city = row[0] if not isinstance(row, dict) else row["city"]
            mae = row[1] if not isinstance(row, dict) else row["mae"]
            if mae is not None and float(mae) > _VOLATILE_ERROR_MIN:
                weak.add(city)

        # Always exclude the fallback set in volatile regime as an additional floor
        return weak | set(_WEAKEST_CITIES_FALLBACK)


# ---------------------------------------------------------------------- #
# Convenience function                                                    #
# ---------------------------------------------------------------------- #


def detect_regime(conn) -> tuple[Regime, Dict[str, Any]]:
    """Module-level convenience wrapper for WeatherRegimeDetector.detect()."""
    return WeatherRegimeDetector(conn).detect()
