"""
Promotion Ladder — evaluates sidecar performance and adjusts stage.

Promotion rules:
  SHADOW → PAPER_SMALL   after 50+ signals with positive counterfactual PnL
  PAPER_SMALL → PAPER_NORMAL  after 30+ trades with net PnL > 0
  Any stage → demoted     if rolling PnL negative for 20+ recent trades
  Auto-DISABLED           after 10 consecutive cycle crashes
  Auto-recover to SHADOW  after 5 crash-free cycles from DISABLED
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from opportunity.types import StrategyStage

log = logging.getLogger(__name__)

# Thresholds
_SHADOW_TO_PAPER_SMALL_SIGNALS = 50
_PAPER_SMALL_TO_NORMAL_TRADES = 30
_DEMOTION_ROLLING_N = 20
_DISABLE_CRASH_COUNT = 10
_RECOVER_CRASH_FREE_CYCLES = 5


class PromotionLadder:
    """
    Evaluates sidecar performance from opportunity_audit and updates sidecar_stages.

    Call `evaluate(conn)` once per cycle from brain.py Step 8.
    """

    def evaluate(self, conn: Any) -> None:
        """Update all sidecar stages based on current audit data. Never raises."""
        try:
            self._evaluate_all(conn)
        except Exception as exc:
            log.warning("PromotionLadder.evaluate failed: %s", exc)

    def _evaluate_all(self, conn: Any) -> None:
        now = datetime.now(timezone.utc).isoformat()

        # Get all known sidecars from audit table
        sources = conn.execute(
            "SELECT DISTINCT source FROM opportunity_audit"
        ).fetchall()

        for row in sources:
            source = row[0]
            self._evaluate_sidecar(conn, source, now)

    def _evaluate_sidecar(self, conn: Any, name: str, now: str) -> None:
        # Ensure row exists
        conn.execute(
            "INSERT OR IGNORE INTO sidecar_stages (name, stage, updated_at) VALUES (?,?,?)",
            (name, StrategyStage.SHADOW.value, now),
        )
        stage_row = conn.execute(
            "SELECT stage, crash_count, crash_free_cycles, quarantine_start_at "
            "FROM sidecar_stages WHERE name=?",
            (name,),
        ).fetchone()
        if not stage_row:
            return

        stage = StrategyStage(stage_row[0])
        crash_count = stage_row[1] or 0
        crash_free = stage_row[2] or 0
        _fence = stage_row[3]  # quarantine_start_at: only count data after this

        # Auto-recover from DISABLED after 5 crash-free cycles
        if stage == StrategyStage.DISABLED:
            if crash_free >= _RECOVER_CRASH_FREE_CYCLES:
                conn.execute(
                    "UPDATE sidecar_stages SET stage=?, updated_at=? WHERE name=?",
                    (StrategyStage.SHADOW.value, now, name),
                )
                log.info("[promotion] %s: DISABLED → SHADOW (recovered)", name)
            return

        # Check for auto-disable on excessive crashes
        if crash_count >= _DISABLE_CRASH_COUNT:
            conn.execute(
                "UPDATE sidecar_stages SET stage=?, updated_at=? WHERE name=?",
                (StrategyStage.DISABLED.value, now, name),
            )
            log.info("[promotion] %s: → DISABLED (%d crashes)", name, crash_count)
            return

        # Count total signals from this sidecar
        total_signals = conn.execute(
            "SELECT COUNT(*) FROM opportunity_audit WHERE source=?", (name,)
        ).fetchone()[0]

        # --- Demotion check (rolling last N trades with positive policy decisions) ---
        recent_pnl = self._rolling_pnl(conn, name, _DEMOTION_ROLLING_N, opened_at_floor=_fence)
        if recent_pnl is not None and recent_pnl < 0:
            # Demote by one step
            new_stage = self._demote(stage)
            if new_stage != stage:
                conn.execute(
                    "UPDATE sidecar_stages SET stage=?, demoted_at=?, updated_at=? WHERE name=?",
                    (new_stage.value, now, now, name),
                )
                log.info("[promotion] %s: %s → %s (rolling PnL negative)", name, stage.value, new_stage.value)
            return

        # --- Promotion checks ---
        if stage == StrategyStage.SHADOW:
            # Need 50+ signals with positive counterfactual
            if total_signals >= _SHADOW_TO_PAPER_SMALL_SIGNALS:
                cf_pnl = self._counterfactual_pnl(conn, name, timestamp_floor=_fence)
                if cf_pnl is not None and cf_pnl > 0:
                    conn.execute(
                        "UPDATE sidecar_stages SET stage=?, promoted_at=?, updated_at=? WHERE name=?",
                        (StrategyStage.PAPER_SMALL.value, now, now, name),
                    )
                    log.info("[promotion] %s: SHADOW → PAPER_SMALL", name)

        elif stage == StrategyStage.PAPER_SMALL:
            # Need 30+ trades with net PnL > 0
            trade_pnl = self._trade_pnl(conn, name, _PAPER_SMALL_TO_NORMAL_TRADES,
                                         opened_at_floor=_fence)
            if trade_pnl is not None and trade_pnl > 0:
                conn.execute(
                    "UPDATE sidecar_stages SET stage=?, promoted_at=?, updated_at=? WHERE name=?",
                    (StrategyStage.PAPER_NORMAL.value, now, now, name),
                )
                log.info("[promotion] %s: PAPER_SMALL → PAPER_NORMAL", name)

        conn.commit()

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _demote(self, stage: StrategyStage) -> StrategyStage:
        """Return the stage one step lower, or SHADOW as floor."""
        ladder = [
            StrategyStage.TRUSTED,
            StrategyStage.PAPER_NORMAL,
            StrategyStage.PAPER_SMALL,
            StrategyStage.SHADOW,
        ]
        try:
            idx = ladder.index(stage)
            return ladder[min(idx + 1, len(ladder) - 1)]
        except ValueError:
            return StrategyStage.SHADOW

    def _rolling_pnl(self, conn: Any, name: str, n: int,
                     opened_at_floor: str | None = None) -> float | None:
        """
        Approximate rolling PnL from positions closed after opportunities from this source.

        Since we don't directly link positions to sidecars, we look at positions
        where strategy_name matches the sidecar source (set via convert_to_signal).

        opened_at_floor: if set, only include positions opened on/after this timestamp
        (legacy data fence for PromotionLadder quarantine).
        """
        try:
            rows = conn.execute(
                """SELECT realized_pnl FROM positions
                   WHERE strategy_name=:name AND realized_pnl IS NOT NULL
                     AND (source_env IN ('paper', 'live') OR source_env IS NULL)
                     AND (:floor IS NULL OR opened_at >= :floor)
                   ORDER BY closed_at DESC LIMIT :n""",
                {"name": name, "floor": opened_at_floor, "n": n},
            ).fetchall()
            if len(rows) < n:
                return None   # insufficient data
            return sum(r[0] for r in rows)
        except Exception:
            return None

    def _counterfactual_pnl(self, conn: Any, name: str,
                             timestamp_floor: str | None = None) -> float | None:
        """
        Estimate counterfactual: sum of predicted_edge on shadow signals.
        Positive = would have been profitable if traded.

        timestamp_floor: if set, only include rows with timestamp >= floor
        (legacy data fence for PromotionLadder quarantine).
        """
        try:
            row = conn.execute(
                """SELECT SUM(predicted_edge) FROM opportunity_audit
                   WHERE source=:name AND policy_decision='SHADOW_ONLY'
                     AND (:floor IS NULL OR timestamp >= :floor)""",
                {"name": name, "floor": timestamp_floor},
            ).fetchone()
            return row[0] if row and row[0] is not None else None
        except Exception:
            return None

    def _trade_pnl(self, conn: Any, name: str, min_n: int,
                   opened_at_floor: str | None = None) -> float | None:
        """Total realized PnL from positions with sufficient count.

        opened_at_floor: if set, only include positions opened on/after this timestamp
        (legacy data fence for PromotionLadder quarantine).
        """
        try:
            rows = conn.execute(
                """SELECT realized_pnl FROM positions
                   WHERE strategy_name=:name AND realized_pnl IS NOT NULL
                     AND (source_env IN ('paper', 'live') OR source_env IS NULL)
                     AND (:floor IS NULL OR opened_at >= :floor)""",
                {"name": name, "floor": opened_at_floor},
            ).fetchall()
            if len(rows) < min_n:
                return None
            return sum(r[0] for r in rows)
        except Exception:
            return None
