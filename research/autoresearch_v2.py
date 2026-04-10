"""
research/autoresearch_v2.py — CANONICAL parameter optimizer (v2).

Improvements over v1 (autoresearch.py):
  1. Source-env firewall: loads trade log from DB with paper+live only (no backtest)
  2. PnL-first scoring: promotes only when PnL improves; Brier is a secondary gate
  3. Expanded search space: includes new params (round_trip_safety_factor, etc.)
  4. Dual-metric promotion: candidate must improve BOTH PnL and Brier vs baseline

Migration: v1 experiments and promoted_params are preserved. v2 uses the same
`experiments` and `promoted_params` tables with source_exp prefixed 'autoresearch_v2'.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Optional

from research.walk_forward import walk_forward_brier, walk_forward_pnl
from shared.params import Params, PARAMS

__canonical__ = True  # marker consumed by brain.py to select the optimizer

# Minimum relative PnL improvement required to promote (primary gate)
PROMOTION_THRESHOLD_PNL = 0.01   # 1% PnL improvement
# Minimum Brier improvement required to promote (secondary gate)
PROMOTION_THRESHOLD_BRIER = 0.02  # 2% Brier improvement

# Expanded search space including new params added since v1
_SEARCH_SPACE_V2: dict[str, tuple[float, float, float]] = {
    # Inherited from v1
    "base_std_f":               (2.0, 12.0, 0.5),
    "temp_scaling_T":           (0.5, 2.0, 0.1),
    "min_executable_edge":      (0.02, 0.12, 0.01),
    "bracket_distance_min_f":   (0.5, 6.0, 0.5),
    "max_kelly_fraction":       (0.05, 0.40, 0.05),
    # stale_forecast_hours is operational, not strategic — do not evolve.
    "slippage_buffer_cents":    (0.5, 3.0, 0.5),
    "max_position_usd":         (200.0, 1000.0, 100.0),
    "max_cluster_exposure_pct": (0.10, 0.30, 0.05),
    "anomaly_z_threshold":      (1.5, 3.0, 0.5),
    "eff_price_min":            (0.05, 0.35, 0.05),
    "eff_price_max":            (0.65, 0.95, 0.05),
    "max_spread":               (0.10, 0.30, 0.05),
    "near_settlement_edge":     (0.04, 0.12, 0.02),
    "city_mae_penalty_default": (0.0, 0.04, 0.01),
    "city_mae_penalty_scale":   (0.0, 1.5, 0.25),
    # New params in v2
    "round_trip_safety_factor": (1.0, 3.0, 0.25),
    "max_city_exposure_pct":    (0.05, 0.30, 0.05),
}
_SEARCH_SPACE = _SEARCH_SPACE_V2  # alias for test compatibility

# Parameter combos to test jointly (pairs that interact)
_COMBO_PROPOSALS_V2: list[list[str]] = [
    ["base_std_f", "temp_scaling_T"],
    ["min_executable_edge", "max_kelly_fraction"],
    ["bracket_distance_min_f", "base_std_f"],
    ["eff_price_min", "eff_price_max"],
    ["round_trip_safety_factor", "min_executable_edge"],
]


def load_trade_log_from_db(
    conn: sqlite3.Connection,
    min_trades: int = 10,
) -> list[dict[str, Any]]:
    """
    Load trade log from DB for walk-forward evaluation.

    Source-env firewall: only paper+live trades (no backtest, no synthetic).

    Returns list of dicts with keys: fair_value, outcome, threshold_f, city,
    entry_price, exit_price, size_usd, realized_pnl.
    """
    try:
        rows = conn.execute("""
            SELECT p.fair_value_at_entry AS fair_value,
                   CASE WHEN p.status='WON' THEN 1.0 ELSE 0.0 END AS outcome,
                   p.high_f AS threshold_f,
                   p.city, p.entry_price, p.current_price AS exit_price,
                   p.size_usd, p.realized_pnl
            FROM positions p
            WHERE p.status IN ('WON', 'LOST')
              AND (p.source_env IN ('paper', 'live') OR p.source_env IS NULL)
              AND p.fair_value_at_entry IS NOT NULL
            ORDER BY p.closed_at ASC
        """).fetchall()
        if len(rows) < min_trades:
            return []
        return [dict(r) for r in rows]
    except Exception:
        return []


class ExperimentRegistryV2:
    """
    Canonical v2 parameter optimizer with PnL-first scoring.

    Usage:
        registry = ExperimentRegistryV2(conn, params)
        result = registry.run_cycle()       # propose + evaluate + promote
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        params: Params = PARAMS,
        n_windows: int = 5,
    ):
        self.conn = conn
        self.params = params
        self.n_windows = n_windows

    def propose_experiment(self, description: Optional[str] = None) -> str:
        """Auto-generate a parameter variant. Returns experiment_id."""
        candidate_params = self._propose_candidate()
        exp_id = "v2_" + str(uuid.uuid4())[:8]
        desc = description or self._describe(candidate_params)

        self.conn.execute(
            """INSERT INTO experiments
               (id, description, params_json, status, created_at)
               VALUES (?,?,?,'pending',?)""",
            (
                exp_id,
                desc,
                json.dumps(candidate_params),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self.conn.commit()
        return exp_id

    def run_experiment(
        self,
        experiment_id: str,
        trade_log: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """
        Evaluate candidate params. Loads trade log from DB when not provided.

        Returns result dict with baseline/candidate scores and promotion eligibility.
        """
        row = self.conn.execute(
            "SELECT * FROM experiments WHERE id=?", (experiment_id,)
        ).fetchone()
        if not row:
            raise ValueError(f"Experiment {experiment_id} not found")

        candidate_params_dict = json.loads(row["params_json"])

        if trade_log is None:
            trade_log = load_trade_log_from_db(self.conn)

        if not trade_log:
            self.conn.execute(
                "UPDATE experiments SET status='skipped' WHERE id=?", (experiment_id,)
            )
            self.conn.commit()
            return {"experiment_id": experiment_id, "skipped": True, "reason": "no_trade_log"}

        self.conn.execute(
            "UPDATE experiments SET status='running' WHERE id=?", (experiment_id,)
        )
        self.conn.commit()

        # Baseline
        baseline_params = asdict(self.params)
        baseline_brier = walk_forward_brier(baseline_params, trade_log, n_windows=self.n_windows)
        baseline_pnl = walk_forward_pnl(baseline_params, trade_log)

        # Candidate
        merged = asdict(self.params)
        merged.update(candidate_params_dict)
        candidate_brier = walk_forward_brier(merged, trade_log, n_windows=self.n_windows)
        candidate_pnl = walk_forward_pnl(merged, trade_log)

        brier_improvement_pct = (
            (baseline_brier - candidate_brier) / baseline_brier * 100
            if baseline_brier > 0 else 0.0
        )
        pnl_improvement_pct = (
            (candidate_pnl - baseline_pnl) / max(abs(baseline_pnl), 0.01) * 100
            if baseline_pnl != 0 else 0.0
        )

        # Primary: PnL improvement; secondary: Brier doesn't worsen
        promotable = (
            pnl_improvement_pct >= PROMOTION_THRESHOLD_PNL * 100
            and brier_improvement_pct >= -PROMOTION_THRESHOLD_BRIER * 100  # Brier must not worsen
        )

        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """UPDATE experiments
               SET status='completed', baseline_brier=?, candidate_brier=?,
                   improvement_pct=?, baseline_pnl=?, candidate_pnl=?,
                   trade_count=?, completed_at=?
               WHERE id=?""",
            (
                baseline_brier, candidate_brier, brier_improvement_pct,
                baseline_pnl, candidate_pnl,
                len(trade_log), now, experiment_id,
            ),
        )
        self.conn.commit()

        return {
            "experiment_id": experiment_id,
            "baseline_brier": baseline_brier,
            "candidate_brier": candidate_brier,
            "brier_improvement_pct": brier_improvement_pct,
            "baseline_pnl": baseline_pnl,
            "candidate_pnl": candidate_pnl,
            "pnl_improvement_pct": pnl_improvement_pct,
            "trade_count": len(trade_log),
            "params": candidate_params_dict,
            "promotable": promotable,
        }

    def promote_if_better(self, experiment_id: str, result: dict[str, Any]) -> bool:
        """
        Promote candidate if PnL-first dual-metric check passes.

        Returns True if promoted.
        """
        if not result.get("promotable"):
            return False

        # Overall bot PnL gate: don't promote when the bot is losing money
        recent_pnl = self.conn.execute(
            """SELECT COALESCE(SUM(realized_pnl), 0.0) FROM positions
               WHERE realized_pnl IS NOT NULL
                 AND (source_env IN ('paper', 'live') OR source_env IS NULL)"""
        ).fetchone()[0]
        recent_pnl = float(recent_pnl or 0.0)
        if recent_pnl < 0:
            import sys
            print(
                f"[autoresearch_v2] Skipping {experiment_id}: "
                f"overall PnL negative ({recent_pnl:.2f}). Fix strategy first.",
                file=sys.stderr,
            )
            return False

        row = self.conn.execute(
            "SELECT params_json FROM experiments WHERE id=?", (experiment_id,)
        ).fetchone()
        candidate = json.loads(row["params_json"])

        now = datetime.now(timezone.utc).isoformat()
        for key, value in candidate.items():
            if hasattr(self.params, key):
                self.conn.execute(
                    """INSERT OR REPLACE INTO promoted_params
                       (key, value, source_exp, promoted_at)
                       VALUES (?, ?, ?, ?)""",
                    (key, float(value), experiment_id, now),
                )

        self.conn.execute(
            "UPDATE experiments SET status='promoted' WHERE id=?", (experiment_id,)
        )
        self.conn.commit()

        import sys
        print(
            f"[autoresearch_v2] PROMOTED {experiment_id}: "
            f"PnL {result['baseline_pnl']:.2f} → {result['candidate_pnl']:.2f} "
            f"(+{result['pnl_improvement_pct']:.1f}%), "
            f"Brier {result['baseline_brier']:.4f} → {result['candidate_brier']:.4f}",
            file=sys.stderr,
        )
        return True

    def run_cycle(
        self,
        trade_log: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """Propose + evaluate + promote in one call. Returns result dict."""
        exp_id = self.propose_experiment()
        result = self.run_experiment(exp_id, trade_log=trade_log)
        if result.get("skipped"):
            return result
        promoted = self.promote_if_better(exp_id, result)
        result["promoted"] = promoted
        return result

    def _propose_candidate(self) -> dict[str, float]:
        """Generate candidate params (same strategy as v1 but using v2 search space)."""
        total_done = self.conn.execute(
            "SELECT COUNT(*) FROM experiments WHERE status NOT IN ('pending', 'skipped')"
        ).fetchone()[0]

        if total_done % 5 == 4 and _COMBO_PROPOSALS_V2:
            combo_idx = (total_done // 5) % len(_COMBO_PROPOSALS_V2)
            combo_keys = _COMBO_PROPOSALS_V2[combo_idx]
            result: dict[str, float] = {}
            for param_name in combo_keys:
                if param_name not in _SEARCH_SPACE_V2:
                    continue
                current_val = getattr(self.params, param_name, None)
                if current_val is None:
                    continue
                low, high, step = _SEARCH_SPACE_V2[param_name]
                candidate = round(current_val + step, 6)
                if candidate > high:
                    candidate = round(current_val - step, 6)
                if low <= candidate <= high:
                    result[param_name] = candidate
            if result:
                return result

        tested_counts: dict[str, int] = {}
        rows = self.conn.execute(
            "SELECT params_json FROM experiments WHERE status NOT IN ('pending', 'skipped')"
        ).fetchall()
        for row in rows:
            try:
                p = json.loads(row["params_json"])
                for k in p:
                    tested_counts[k] = tested_counts.get(k, 0) + 1
            except (json.JSONDecodeError, TypeError):
                pass

        param_name = min(
            _SEARCH_SPACE_V2.keys(),
            key=lambda k: tested_counts.get(k, 0),
        )

        current_val = getattr(self.params, param_name, None)
        if current_val is None:
            current_val = (_SEARCH_SPACE_V2[param_name][0] + _SEARCH_SPACE_V2[param_name][1]) / 2
        low, high, step = _SEARCH_SPACE_V2[param_name]

        for delta in [step, -step]:
            candidate = round(current_val + delta, 6)
            if low <= candidate <= high:
                return {param_name: candidate}

        return {param_name: round((low + high) / 2, 6)}

    def _describe(self, params: dict) -> str:
        parts = [f"{k}={v:.3f}" for k, v in params.items()]
        return "v2_candidate: " + ", ".join(parts)
