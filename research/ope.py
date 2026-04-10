"""
Direct-method Off-Policy Evaluation (OPE) for promotion veto.

Acts as a SECONDARY veto after evolve_params' existing counterfactual + bootstrap
check decides to promote. Insufficient data → no veto. Any exception → no veto.

Usage:
    _ope = DirectMethodEvaluator()
    if _ope.fit(conn):
        if _ope.veto_promotion(conn, key, current_val, candidate_val):
            continue  # blocked
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Optional

log = logging.getLogger(__name__)

# Params for which OPE veto is meaningful (threshold-based)
_THRESHOLD_PARAMS = {"min_executable_edge", "near_settlement_edge", "bracket_distance_min_f"}

# k-NN for predict()
_K_NEIGHBORS = 5

# OPE blocks promotion only if candidate expected PnL is worse by > this fraction
_VETO_MARGIN = 0.03   # 3% worse than current → veto


class DirectMethodEvaluator:
    """
    Direct-method OPE: fit a reward model on historical trades, then use it to
    estimate expected reward under current vs candidate policy parameters.

    All methods are safe: fit() returns False on insufficient data, predict()
    returns None on miss, veto_promotion() returns False (no veto) on any failure.
    """

    def __init__(self) -> None:
        # Stored as list of (edge, lead_hours, pnl) tuples after fit()
        self._trades: list[tuple[float, float, float]] = []
        self._fitted = False

    # ------------------------------------------------------------------
    # fit
    # ------------------------------------------------------------------

    def fit(self, conn: sqlite3.Connection, min_trades: int = 50) -> bool:
        """
        Load recent settled positions. Returns True if enough data, False otherwise.
        Never raises.
        """
        try:
            rows = conn.execute(
                """SELECT edge_at_entry, lead_hours_at_entry, realized_pnl
                   FROM positions
                   WHERE status IN ('WON', 'LOST')
                     AND realized_pnl IS NOT NULL
                     AND edge_at_entry IS NOT NULL
                   ORDER BY closed_at DESC
                   LIMIT 500"""
            ).fetchall()
            if len(rows) < min_trades:
                self._fitted = False
                return False
            self._trades = [
                (float(r[0]), float(r[1]) if r[1] is not None else 24.0, float(r[2]))
                for r in rows
            ]
            self._fitted = True
            return True
        except Exception as exc:
            log.debug("[ope] fit failed: %s", exc)
            self._fitted = False
            return False

    # ------------------------------------------------------------------
    # predict
    # ------------------------------------------------------------------

    def predict(self, city: str, edge: float, lead_hours: float) -> Optional[float]:
        """
        k-NN reward estimate: average PnL of the k nearest trades by (edge, lead_hours).
        Returns None if not fitted or no neighbors found. Never raises.
        """
        if not self._fitted or not self._trades:
            return None
        try:
            # Normalise: edge ∈ [0,1], lead_hours ∈ [0,~168]
            edge_scale = 1.0
            lead_scale = 168.0

            def dist(t: tuple) -> float:
                de = (t[0] - edge) / edge_scale
                dl = (t[1] - lead_hours) / lead_scale
                return de * de + dl * dl

            sorted_trades = sorted(self._trades, key=dist)
            neighbors = sorted_trades[:_K_NEIGHBORS]
            if not neighbors:
                return None
            return sum(t[2] for t in neighbors) / len(neighbors)
        except Exception as exc:
            log.debug("[ope] predict failed: %s", exc)
            return None

    # ------------------------------------------------------------------
    # veto_promotion
    # ------------------------------------------------------------------

    def veto_promotion(
        self,
        conn: sqlite3.Connection,
        param_key: str,
        current_val: float,
        candidate_val: float,
    ) -> bool:
        """
        Returns True to BLOCK the promotion, False to allow it.

        Only meaningful for threshold params. For non-threshold params, returns False
        (no veto). Insufficient data or any exception → False (no veto).
        """
        if not self._fitted:
            return False
        if param_key not in _THRESHOLD_PARAMS:
            return False

        try:
            lo = min(current_val, candidate_val)
            hi = max(current_val, candidate_val)
            widening = candidate_val < current_val  # relaxed threshold → more trades

            # Estimate expected PnL of trades in the marginal zone
            marginal_trades = [t for t in self._trades if lo <= t[0] < hi]
            if len(marginal_trades) < 3:
                return False  # insufficient evidence, no veto

            marginal_avg = sum(t[2] for t in marginal_trades) / len(marginal_trades)
            baseline_avg = sum(t[2] for t in self._trades) / len(self._trades)

            if widening:
                # Candidate adds marginal trades — estimate blended PnL
                n_current = len(self._trades)
                n_marginal = len(marginal_trades)
                candidate_avg = (
                    baseline_avg * n_current + marginal_avg * n_marginal
                ) / (n_current + n_marginal)
            else:
                # Candidate removes marginal trades — estimate PnL without them
                n_kept = len(self._trades) - len(marginal_trades)
                if n_kept <= 0:
                    return False
                kept_sum = sum(t[2] for t in self._trades) - sum(t[2] for t in marginal_trades)
                candidate_avg = kept_sum / n_kept

            # Veto if candidate expected PnL is worse by more than _VETO_MARGIN
            if baseline_avg != 0:
                relative_change = (candidate_avg - baseline_avg) / abs(baseline_avg)
            else:
                relative_change = 0.0

            if relative_change < -_VETO_MARGIN:
                log.info(
                    "[ope] veto_promotion: %s %.4f→%.4f "
                    "candidate_avg=%.4f baseline=%.4f (rel=%.1f%%)",
                    param_key, current_val, candidate_val,
                    candidate_avg, baseline_avg, relative_change * 100,
                )
                return True  # BLOCK

            return False

        except Exception as exc:
            log.debug("[ope] veto_promotion failed: %s", exc)
            return False
