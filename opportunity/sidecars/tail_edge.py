"""
TailEdgeSidecar — recovers edge from markets that ValueEntry rejects.

ValueEntry rejects markets whose effective_price falls outside
[eff_price_min, eff_price_max]. This sidecar scans those rejected markets,
buckets by price decile, and looks up historical win_rate from KnowledgeStore.
Uses isotonic regression to monotonically calibrate raw probabilities.

Emits an Opportunity if:
  - calibrated_edge > 0.03
  - n_observations >= 20 in this decile bucket
"""
from __future__ import annotations

import logging
import math
from typing import Any

from opportunity.types import (
    CycleSnapshot, Opportunity, OpportunitySidecar, StrategyStage,
)

log = logging.getLogger(__name__)

_MIN_EDGE = 0.03
_MIN_OBS = 20


class TailEdgeSidecar(OpportunitySidecar):
    """
    Discovers edge in tail markets (extreme price deciles) that ValueEntry skips.
    """

    @property
    def name(self) -> str:
        return "tail_edge"

    @property
    def stage(self) -> StrategyStage:
        return StrategyStage.SHADOW

    def generate_opportunities(self, snapshot: CycleSnapshot) -> list[Opportunity]:
        try:
            return self._generate(snapshot)
        except Exception as exc:
            log.warning("[TailEdgeSidecar] error: %s", exc)
            return []

    def _generate(self, snapshot: CycleSnapshot) -> list[Opportunity]:
        from core.forecaster import compute_fair_value

        opps: list[Opportunity] = []
        conn = snapshot.conn
        if conn is None:
            return []

        for mkt in snapshot.markets:
            try:
                city = mkt.get("city", "")
                target_date = mkt.get("target_date", "")
                market_price = float(mkt.get("market_price") or 0.5)
                high_f = mkt.get("high_f")
                low_f = mkt.get("low_f")
                market_type = mkt.get("market_type", "above")
                market_id = mkt.get("id", "")
                ticker = mkt.get("ticker", "")

                if not city or not target_date:
                    continue

                # Compute fair value from forecasts
                # Signature: (forecasts, city, target_date, market_type, high_f, low_f, params, conn)
                try:
                    fv_result = compute_fair_value(
                        snapshot.forecasts, city, target_date,
                        market_type, high_f, low_f, snapshot.params, conn=conn,
                    )
                    fv = fv_result[0] if isinstance(fv_result, tuple) else fv_result
                except Exception:
                    continue

                if fv is None:
                    continue

                # Determine price decile (0-9)
                decile = min(9, int(market_price * 10))

                # Query historical win_rate for this city × decile
                n_obs, win_rate = self._query_bucket(conn, city, decile)

                if n_obs < _MIN_OBS:
                    continue

                # Calibrate win_rate using isotonic regression
                calibrated_p = self._calibrate(conn, city, market_price)
                if calibrated_p is None:
                    calibrated_p = win_rate

                # Compute calibrated edge for YES side
                # If calibrated_p > market_price → YES edge; else NO edge
                if calibrated_p > market_price:
                    side = "YES"
                    edge = calibrated_p - market_price
                else:
                    side = "NO"
                    edge = (1.0 - calibrated_p) - (1.0 - market_price)

                if edge < _MIN_EDGE:
                    continue

                epistemic = 1.0 / math.sqrt(n_obs)

                opps.append(Opportunity(
                    source=self.name,
                    market_id=market_id,
                    ticker=ticker,
                    city=city,
                    target_date=target_date,
                    market_type=market_type,
                    high_f=high_f,
                    low_f=low_f,
                    side=side,
                    market_price=market_price,
                    predicted_fair_value=calibrated_p,
                    predicted_edge=edge,
                    confidence=min(1.0, n_obs / 100.0),
                    epistemic_uncertainty=epistemic,
                    aleatoric_uncertainty=0.05,
                    reason_code="decile_edge",
                    supporting_features={
                        "decile": decile,
                        "n_obs": n_obs,
                        "win_rate_raw": win_rate,
                        "calibrated_p": calibrated_p,
                    },
                ))

            except Exception as exc:
                log.debug("[TailEdgeSidecar] market %s error: %s", mkt.get("id"), exc)
                continue

        return opps

    def _query_bucket(self, conn: Any, city: str, decile: int) -> tuple[int, float]:
        """Query win_rate and n_obs for city × decile from positions history."""
        try:
            # Price bucket: decile / 10.0 to (decile + 1) / 10.0
            low_price = decile / 10.0
            high_price = (decile + 1) / 10.0
            row = conn.execute(
                """SELECT COUNT(*) as n,
                          SUM(CASE WHEN status='WON' THEN 1.0 ELSE 0.0 END) / COUNT(*) as wr
                   FROM positions
                   WHERE city=? AND entry_price >= ? AND entry_price < ?
                   AND status IN ('WON','LOST')""",
                (city, low_price, high_price),
            ).fetchone()
            n = row[0] if row else 0
            wr = row[1] if (row and row[1] is not None) else 0.5
            return n, wr
        except Exception:
            return 0, 0.5

    def _calibrate(self, conn: Any, city: str, market_price: float) -> float | None:
        """
        Fit isotonic regression over (entry_price → actual outcome) for this city,
        then interpolate at market_price.

        Uses sklearn when available; falls back to pure-Python PAVA otherwise.
        Returns None when there is insufficient data (< 10 observations).
        """
        try:
            rows = conn.execute(
                """SELECT entry_price,
                          CASE WHEN status='WON' THEN 1.0 ELSE 0.0 END as outcome
                   FROM positions
                   WHERE city=? AND status IN ('WON','LOST')
                   ORDER BY entry_price""",
                (city,),
            ).fetchall()
            if len(rows) < 10:
                return None

            prices = [r[0] for r in rows]
            outcomes = [r[1] for r in rows]

            # Try sklearn first
            try:
                from sklearn.isotonic import IsotonicRegression
                import numpy as np
                ir = IsotonicRegression(out_of_bounds="clip")
                ir.fit(np.array(prices), np.array(outcomes))
                return float(ir.predict([market_price])[0])
            except ImportError:
                pass  # fall through to PAVA

            # Pure-Python PAVA (pool adjacent violators algorithm)
            fitted = _pava(prices, outcomes)

            # Interpolate at market_price
            if market_price <= prices[0]:
                return fitted[0]
            if market_price >= prices[-1]:
                return fitted[-1]
            for i in range(len(prices) - 1):
                if prices[i] <= market_price <= prices[i + 1]:
                    span = prices[i + 1] - prices[i]
                    if span == 0:
                        return fitted[i]
                    t = (market_price - prices[i]) / span
                    return fitted[i] + t * (fitted[i + 1] - fitted[i])
            return fitted[-1]
        except Exception:
            return None


def _pava(xs: list[float], ys: list[float]) -> list[float]:
    """
    Pool Adjacent Violators Algorithm — returns monotonically non-decreasing
    fitted values for the given (x, y) pairs (already sorted by x).
    """
    # Start with a copy
    result = list(ys)
    n = len(result)
    i = 0
    while i < n - 1:
        if result[i] > result[i + 1]:
            # Find the block and average
            j = i + 1
            while j < n and result[i] > result[j]:
                j += 1
            avg = sum(result[i:j]) / (j - i)
            for k in range(i, j):
                result[k] = avg
            # Back up to check previous blocks
            i = max(0, i - 1)
        else:
            i += 1
    return result
