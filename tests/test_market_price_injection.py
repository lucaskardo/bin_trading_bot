"""
Phase 2 — Market price injection tests.

Verifies that brain.run_cycle() correctly injects live market prices into
open positions so lifecycle exit rules (convergence) can fire.

Investigation confirmed: market ticker and position ticker both use the
same format (copied from Kalshi API → market dict → signal.ticker → DB).
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Any

import pytest

from shared.params import Params
from shared.types import ModelForecast
from state.db import init_db
from strategy_router.brain import Brain


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _db(tmp_path):
    return init_db(tmp_path / "price_inject.db")


def _params(**kw) -> Params:
    p = Params()
    p.base_std_f = 4.0
    p.temp_scaling_T = 1.0
    p.use_empirical_ensemble = False
    p.use_monte_carlo = False
    p.min_executable_edge = 0.05
    p.min_depth_usd = 0.0
    p.min_open_interest = 0
    p.bracket_distance_min_f = 0.0
    p.skip_same_day_markets = False
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def _future_date(days=5):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _insert_holding_position(conn, ticker="KXHIGH-NYC-75", entry_price=0.40) -> int:
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "INSERT INTO positions (ticker, city, target_date, market_type, side, "
        "entry_price, size_usd, status, strategy_name, opened_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (ticker, "NYC", _future_date(), "above", "YES",
         entry_price, 50.0, "HOLDING", "value_entry", now),
    )
    conn.commit()
    return cur.lastrowid


def _load_open_positions(conn) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM positions
           WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE',
                                'EXITED_STOP','EXITED_PRE_SETTLEMENT')"""
    ).fetchall()
    return [dict(r) for r in rows]


def _market(ticker="KXHIGH-NYC-75", market_price=0.55) -> dict[str, Any]:
    return {
        "id": "mkt1",
        "ticker": ticker,
        "city": "NYC",
        "target_date": _future_date(),
        "market_price": market_price,
        "high_f": 75.0,
        "low_f": None,
        "market_type": "above",
        "open_interest": 1000,
        "spread": None,
        "exchange": "kalshi",
        "target_size_usd": 100.0,
    }


def _forecast(target_days=5, predicted_high_f=80.0) -> ModelForecast:
    return ModelForecast(
        model_name="GFS",
        city="NYC",
        target_date=_future_date(days=target_days),
        predicted_high_f=predicted_high_f,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestMarketPriceInjection:
    def test_matching_ticker_injects_current_price(self, tmp_path):
        """When market ticker matches position ticker, current_price is updated."""
        conn = _db(tmp_path)
        _insert_holding_position(conn, ticker="KXHIGH-NYC-75", entry_price=0.40)
        brain = Brain(conn=conn, params=_params(), dry_run=True)

        # Intercept lifecycle to capture what positions were passed
        captured_positions: list[dict] = []
        original_run_lifecycle = brain.__class__.__dict__.get("run_cycle")

        from execution.lifecycle import run_lifecycle_cycle as orig_llc
        injected_prices: list[float] = []

        import strategy_router.brain as brain_mod
        original_rlc = brain_mod.run_lifecycle_cycle

        def capturing_rlc(positions, forecasts, settlement_results=None, params=None, conn=None, **kwargs):
            for pos in positions:
                if pos.get("ticker") == "KXHIGH-NYC-75":
                    cp = pos.get("current_price")
                    if cp is not None:
                        injected_prices.append(cp)
            return original_rlc(positions, forecasts, settlement_results=settlement_results,
                                params=params, conn=conn, **kwargs)

        brain_mod.run_lifecycle_cycle = capturing_rlc
        try:
            markets = [_market(ticker="KXHIGH-NYC-75", market_price=0.55)]
            forecasts = [_forecast()]
            open_positions = _load_open_positions(conn)
            brain.run_cycle(markets, forecasts, open_positions=open_positions)
        finally:
            brain_mod.run_lifecycle_cycle = original_rlc

        assert len(injected_prices) == 1, "Expected current_price to be injected"
        assert injected_prices[0] == pytest.approx(0.55), (
            f"Expected current_price=0.55 but got {injected_prices[0]}"
        )

    def test_no_matching_ticker_keeps_entry_price(self, tmp_path):
        """When market ticker doesn't match, current_price stays at entry_price."""
        conn = _db(tmp_path)
        _insert_holding_position(conn, ticker="KXHIGH-NYC-75", entry_price=0.40)
        brain = Brain(conn=conn, params=_params(), dry_run=True)

        import strategy_router.brain as brain_mod
        original_rlc = brain_mod.run_lifecycle_cycle
        injected_prices: list[float] = []

        def capturing_rlc(positions, forecasts, settlement_results=None, params=None, conn=None, **kwargs):
            for pos in positions:
                if pos.get("ticker") == "KXHIGH-NYC-75":
                    injected_prices.append(pos.get("current_price"))
            return original_rlc(positions, forecasts, settlement_results=settlement_results,
                                params=params, conn=conn, **kwargs)

        brain_mod.run_lifecycle_cycle = capturing_rlc
        try:
            # Different ticker — no match
            markets = [_market(ticker="KXHIGH-NYC-80", market_price=0.55)]
            forecasts = [_forecast()]
            open_positions = _load_open_positions(conn)
            brain.run_cycle(markets, forecasts, open_positions=open_positions)
        finally:
            brain_mod.run_lifecycle_cycle = original_rlc

        # current_price should not have been set (None or missing)
        assert len(injected_prices) == 1
        assert injected_prices[0] is None, (
            f"No ticker match should leave current_price as None, got {injected_prices[0]}"
        )
