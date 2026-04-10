"""
Phase 1.3 — ConvergenceExit Shadow Strategy.

Monitors ALL open positions (regardless of originating strategy).
Generates exit signals using cost-aware EV comparison, mirroring lifecycle.py
Exit Rule 3: exit when hold_ev <= net_exit_value.

is_live = False: signals are logged with is_shadow=1 but never executed.
Tracks hypothetical PnL to prove/disprove early-exit profitability.
"""

from __future__ import annotations

import statistics
from typing import Any

from shared.params import Params, PARAMS
from shared.types import ModelForecast
from strategies.base import BaseStrategy, Signal
from core.forecaster import compute_fair_value
from strategies.value_entry import _build_consensus
from execution.orderbook import get_exit_price


class ConvergenceExitStrategy(BaseStrategy):
    """
    Shadow strategy: log exit signal when market converges to fair value.

    Does NOT originate new entry positions.
    """

    name = "convergence_exit"
    is_live = False
    version = "1.0.0"

    def generate_signals(
        self,
        markets: list[dict[str, Any]],
        forecasts: list[ModelForecast],
        params: Params = PARAMS,
        conn: Any = None,
    ) -> list[Signal]:
        """Returns no signals — this strategy generates no entry positions.

        NOTE: This method is vestigial. The actual convergence exit logic lives in
        execution/lifecycle.py (Exit Rule 3: market_converged). The manage_positions()
        method on this class tracks hypothetical exits for shadow analysis only.
        Do NOT delete this class yet — it participates in scorecard + promotion pipeline.
        """
        return []

    def manage_positions(
        self,
        open_positions: list[dict[str, Any]],
        forecasts: list[ModelForecast],
        params: Params = PARAMS,
    ) -> list[dict[str, Any]]:
        """Flag positions where market has converged within threshold of fair value."""
        actions: list[dict[str, Any]] = []

        for pos in open_positions:
            city = pos.get("city", "")
            target_date = pos.get("target_date", "")
            current_price = pos.get("current_price", pos.get("entry_price", 0.5))
            high_f = pos.get("high_f")

            market_type = pos.get("market_type", "high_temp")
            low_f = pos.get("low_f")

            consensus_f, _, _, n_models = _build_consensus(forecasts, city, target_date)
            if consensus_f is None or n_models == 0 or high_f is None:
                actions.append({"position_id": pos.get("id"), "action": "hold", "reason": ""})
                continue

            fair_value, _, _, _ = compute_fair_value(
                forecasts, city, target_date, market_type, high_f, low_f, params, conn=None
            )
            if fair_value is None:
                actions.append({"position_id": pos.get("id"), "action": "hold", "reason": ""})
                continue

            side = (pos.get("side") or "YES").upper()
            exchange = pos.get("exchange", "polymarket")
            net_exit_value = get_exit_price(current_price, side, params, exchange=exchange)
            hold_ev = fair_value if side == "YES" else (1.0 - fair_value)

            if hold_ev <= net_exit_value:
                actions.append({
                    "position_id": pos.get("id"),
                    "action": "exit",
                    "reason": "exit_ev_negative",
                    "is_shadow": True,
                    "hold_ev": hold_ev,
                    "net_exit_value": net_exit_value,
                    "fair_value": fair_value,
                    "current_price": current_price,
                })
            else:
                actions.append({"position_id": pos.get("id"), "action": "hold", "reason": ""})

        return actions

    def evaluate(self, recent_trades: list[dict[str, Any]]) -> dict[str, Any]:
        if not recent_trades:
            return {"sharpe": 0.0, "brier": 0.5, "win_rate": 0.0, "trade_count": 0}
        pnls = [t.get("realized_pnl", 0.0) for t in recent_trades]
        wins = sum(1 for p in pnls if p > 0)
        mean_pnl = statistics.mean(pnls)
        std_pnl = statistics.stdev(pnls) if len(pnls) > 1 else 1e-9
        return {
            "sharpe": mean_pnl / std_pnl if std_pnl > 0 else 0.0,
            "brier": 0.25,
            "win_rate": wins / len(pnls),
            "trade_count": len(recent_trades),
        }
