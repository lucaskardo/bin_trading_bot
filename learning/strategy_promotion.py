"""
Strategy Auto-Promotion — promote shadow strategies to live once they prove profitability.

Uses signal_log + settlement_cache to compute hypothetical PnL without requiring
actual executed trades. Writes promotion record to strategy_registry table.

Criteria for promotion (counterfactual gates):
  - 50+ signals in signal_log for the strategy
  - At least 50 SETTLED counterfactuals (signal_log joined to settlement_cache)
  - Win rate >= 55% on settled signals
  - Hypothetical PnL positive across settled signals
  - Sharpe ratio >= 0.5 (mean_pnl / std_pnl across settled signals)

The settled-counterfactual requirement prevents premature promotion based on
unresolved signals or lucky early runs with insufficient sample size.
"""
from __future__ import annotations

import logging
import sqlite3

log = logging.getLogger(__name__)


def _ensure_strategy_registry(conn: sqlite3.Connection) -> None:
    """Create strategy_registry table if it does not yet exist."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS strategy_registry (
            name TEXT PRIMARY KEY,
            is_live INTEGER NOT NULL DEFAULT 0,
            promoted_at TEXT,
            signal_count INTEGER NOT NULL DEFAULT 0,
            hyp_pnl REAL,
            notes TEXT
        )
    """)
    conn.commit()


def check_strategy_promotion(conn: sqlite3.Connection, source_env: str = 'paper') -> None:
    """Promote shadow strategies to live if they have 50+ signals with positive hypothetical PnL.

    Reads signal_log for strategy signal counts, joins with settlement_cache to compute
    hypothetical PnL, and writes promotion records to strategy_registry.
    Never raises — best-effort.
    """
    try:
        _ensure_strategy_registry(conn)

        # Find shadow strategies with 50+ signals in signal_log
        rows = conn.execute(
            """SELECT strategy_name, COUNT(*) as signal_count
               FROM signal_log
               WHERE strategy_name IS NOT NULL
                 AND (source_env IN ('paper', 'live') OR source_env IS NULL)
                 AND strategy_name NOT IN (
                     SELECT name FROM strategy_registry WHERE is_live=1
                 )
               GROUP BY strategy_name
               HAVING signal_count >= 50"""
        ).fetchall()

        for row in rows:
            strategy_name = row[0]
            signal_count = row[1]

            # Compute hypothetical PnL by joining signal_log with settlement_cache
            # signal_log has: fair_value, side (as 'side' or rejection_reason implies direction),
            # city, target_date.
            # settlement_cache has: actual_high_f (but we need outcome as 0/1).
            # We reconstruct outcome from threshold_f and actual_high_f.
            hyp_rows = conn.execute(
                """SELECT sl.fair_value, sl.side, sl.threshold_f, sl.market_type,
                          sc.actual_high_f
                   FROM signal_log sl
                   JOIN settlement_cache sc
                     ON sc.city = sl.city AND sc.target_date = sl.target_date
                   WHERE sl.strategy_name = ?
                     AND (sl.source_env IN ('paper', 'live') OR sl.source_env IS NULL)
                     AND sc.actual_high_f IS NOT NULL
                     AND sl.fair_value IS NOT NULL
                     AND sl.threshold_f IS NOT NULL""",
                (strategy_name,)
            ).fetchall()

            # Require at least 50 settled counterfactuals (gate: sample size)
            if len(hyp_rows) < 50:
                log.debug(
                    "check_strategy_promotion: %s has only %d settled signals (need 50)",
                    strategy_name, len(hyp_rows)
                )
                continue

            total_pnl = 0.0
            pnl_per_trade: list[float] = []
            wins = 0
            for fair_value, side, threshold_f, market_type, actual_high_f in hyp_rows:
                if fair_value is None or threshold_f is None or actual_high_f is None:
                    continue
                # Determine if YES would have won
                mt = (market_type or "above").lower()
                if mt == "above":
                    yes_won = actual_high_f >= threshold_f
                elif mt == "below":
                    yes_won = actual_high_f < threshold_f  # strict < matches Polymarket settlement
                else:
                    continue  # band — skip

                direction = (side or "YES").upper()
                if direction == "YES":
                    outcome = 1 if yes_won else 0
                    trade_pnl = (1 - float(fair_value)) if outcome == 1 else -float(fair_value)
                else:
                    outcome = 1 if not yes_won else 0
                    trade_pnl = float(fair_value) if outcome == 1 else -(1 - float(fair_value))
                total_pnl += trade_pnl
                pnl_per_trade.append(trade_pnl)
                if trade_pnl > 0:
                    wins += 1

            n_settled = len(pnl_per_trade)
            if n_settled == 0:
                continue

            win_rate = wins / n_settled
            if win_rate < 0.55:
                log.debug(
                    "check_strategy_promotion: %s win_rate=%.2f < 0.55 (gate: counterfactual win rate)",
                    strategy_name, win_rate
                )
                continue

            # Sharpe gate
            import statistics as _stats
            mean_pnl = total_pnl / n_settled
            std_pnl = _stats.stdev(pnl_per_trade) if n_settled > 1 else 0.0
            # Zero variance + positive mean → perfect consistency, treat as high Sharpe (capped at 3.0)
            sharpe = mean_pnl / std_pnl if std_pnl > 1e-9 else min(mean_pnl * 1000.0, 3.0)
            if sharpe < 0.5:
                log.debug(
                    "check_strategy_promotion: %s sharpe=%.2f < 0.5 (gate: counterfactual Sharpe)",
                    strategy_name, sharpe
                )
                continue

            if total_pnl > 0:
                from datetime import datetime, timezone
                now = datetime.now(timezone.utc).isoformat()
                notes = (
                    f"auto-promoted via check_strategy_promotion: "
                    f"settled={n_settled}, win_rate={win_rate:.2f}, sharpe={sharpe:.2f}"
                )
                conn.execute(
                    """INSERT OR REPLACE INTO strategy_registry
                       (name, is_live, promoted_at, signal_count, hyp_pnl, notes)
                       VALUES (?,1,?,?,?,?)""",
                    (strategy_name, now, signal_count, total_pnl, notes)
                )
                conn.commit()
                log.info(
                    "Strategy '%s' promoted to live (signals=%d, settled=%d, "
                    "hyp_pnl=%.4f, win_rate=%.2f, sharpe=%.2f)",
                    strategy_name, signal_count, n_settled, total_pnl, win_rate, sharpe
                )
    except Exception as e:
        log.debug("check_strategy_promotion: %s", e)
