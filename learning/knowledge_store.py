"""KnowledgeStore — aggregates learning data once per cycle for all components."""
from __future__ import annotations
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Set, Optional, Tuple

log = logging.getLogger(__name__)


class KnowledgeStore:
    """Computed once per cycle; passed to strategies and lifecycle for data-driven decisions."""

    def __init__(self, conn, source_env: str = 'paper'):
        self._conn = conn
        self._source_env = source_env
        self._accuracy_cache: Optional[Dict] = None
        self._win_rate_cache: Optional[Dict] = None
        self._correlation_cache: Optional[Dict] = None
        self._decay_cache: Optional[Dict] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def city_forecast_accuracy(self, city: str) -> Dict[str, Dict]:
        """Returns {model: {mae, bias, n_obs}} for the given city."""
        data = self._load_accuracy()
        return data.get(city, {})

    def city_win_rate(self, city: str) -> float:
        """Win rate from settled trades for the given city. Returns 0.5 on no data."""
        data = self._load_win_rates()
        return data.get(city, 0.5)

    def model_exclusions(self, city: str) -> Set[str]:
        """Models with MAE > 3x the best model MAE for this city."""
        accuracy = self.city_forecast_accuracy(city)
        if not accuracy:
            return set()
        maes = {m: v.get("mae", float("inf")) for m, v in accuracy.items() if v.get("n_obs", 0) >= 5}
        if not maes:
            return set()
        best_mae = min(maes.values())
        if best_mae <= 0:
            return set()
        return {m for m, mae in maes.items() if mae > 3 * best_mae}

    def optimal_kelly(self, city: str) -> float:
        """Kelly fraction based on win rate and accuracy. Clamped [0.0, 0.25]."""
        win_rate = self.city_win_rate(city)
        # Simple Kelly: f = win_rate - (1-win_rate) = 2*win_rate - 1
        kelly = max(0.0, 2 * win_rate - 1)
        return min(kelly, 0.25)

    def correlation(self, city_a: str, city_b: str) -> float:
        """Pairwise temperature correlation from settlement data. Returns 0.2 on no data."""
        if city_a == city_b:
            return 1.0
        data = self._load_correlations()
        key = tuple(sorted([city_a, city_b]))
        return data.get(key, 0.2)

    def edge_decay_rate(self, lead_bucket: str) -> float:
        """Alpha from exponential edge decay fit for this lead bucket. Returns 0.0 on no data."""
        data = self._load_decay()
        return data.get(lead_bucket, 0.0)

    # ------------------------------------------------------------------
    # Private loaders (lazy, cached)
    # ------------------------------------------------------------------

    def _load_accuracy(self) -> Dict:
        if self._accuracy_cache is not None:
            return self._accuracy_cache
        result: Dict = {}
        try:
            # accuracy_stats schema: (city, model_name, mae, n, computed_at)
            rows = self._conn.execute(
                "SELECT city, model_name, mae, n FROM accuracy_stats"
            ).fetchall()
            for row in rows:
                result.setdefault(row["city"], {})[row["model_name"]] = {
                    "mae": float(row["mae"] or 0.0),
                    "bias": 0.0,  # not available in aggregated schema
                    "n_obs": int(row["n"] or 0),
                }
        except Exception as e:
            log.debug("KnowledgeStore._load_accuracy: %s", e)
        self._accuracy_cache = result
        return result

    def _load_win_rates(self) -> Dict:
        if self._win_rate_cache is not None:
            return self._win_rate_cache
        result: Dict = {}
        try:
            rows = self._conn.execute(
                """
                SELECT city,
                       SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END) * 1.0 / COUNT(*) as win_rate,
                       COUNT(*) as n
                FROM positions
                WHERE status IN ('WON','LOST')
                  AND (source_env IN ('paper', 'live') OR source_env IS NULL)
                GROUP BY city
                HAVING n >= 5
                """
            ).fetchall()
            for city, win_rate, _ in rows:
                result[city] = win_rate or 0.5
        except Exception as e:
            log.debug("KnowledgeStore._load_win_rates: %s", e)
        self._win_rate_cache = result
        return result

    def _load_correlations(self) -> Dict:
        if self._correlation_cache is not None:
            return self._correlation_cache
        result: Dict = {}
        try:
            rows = self._conn.execute(
                "SELECT city_a, city_b, correlation FROM city_correlations"
            ).fetchall()
            for city_a, city_b, corr in rows:
                result[tuple(sorted([city_a, city_b]))] = corr or 0.2
        except Exception as e:
            log.debug("KnowledgeStore._load_correlations: %s", e)
        self._correlation_cache = result
        return result

    def _load_decay(self) -> Dict:
        if self._decay_cache is not None:
            return self._decay_cache
        result: Dict = {}
        try:
            rows = self._conn.execute(
                "SELECT lead_bucket, alpha FROM edge_decay_params"
            ).fetchall()
            for lead_bucket, alpha in rows:
                result[lead_bucket] = alpha or 0.0
        except Exception as e:
            log.debug("KnowledgeStore._load_decay: %s", e)
        self._decay_cache = result
        return result
