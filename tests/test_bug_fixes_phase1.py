"""
Phase 1 regression tests — fee routing, YES-side PnL, and mid-price.

Written BEFORE fixes so they fail first; after fixes all must pass.
"""
from __future__ import annotations

import dataclasses
import sqlite3

import pytest

from execution.orderbook import (
    get_executable_price,
    get_exit_price,
    kalshi_taker_fee,
    polymarket_fee,
)
from risk.guards import get_daily_loss
from shared.params import PARAMS


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _p(**kw):
    """Return a Params copy with overrides."""
    return dataclasses.replace(PARAMS, **kw)


def _conn_no_pnl() -> sqlite3.Connection:
    """In-memory SQLite with an empty daily_pnl table."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE daily_pnl (date TEXT PRIMARY KEY, realized_pnl REAL)"
    )
    return conn


# ─────────────────────────────────────────────────────────────────────────────
# BUG 1: fee pipeline must route by exchange
# ─────────────────────────────────────────────────────────────────────────────

class TestFeeRoutingByExchange:
    """get_executable_price and get_exit_price must select fee formula by exchange."""

    def test_polymarket_executable_price_lower_than_kalshi(self):
        """
        At YES price=0.50, Polymarket fee (0.02*(1-0.50)=0.01) < Kalshi fee
        (0.07*0.50*0.50=0.0175).  Polymarket executable_price must be lower.
        """
        p = _p(slippage_buffer_cents=0.0)
        info_poly  = get_executable_price("T1", "YES", 100.0, 0.50, exchange="polymarket", params=p)
        info_kalshi = get_executable_price("T1", "YES", 100.0, 0.50, exchange="kalshi",    params=p)
        assert info_poly.executable_price < info_kalshi.executable_price

    def test_polymarket_fees_est_matches_polymarket_formula(self):
        """fees_est for exchange='polymarket' must equal polymarket_fee, not kalshi."""
        p = _p(slippage_buffer_cents=0.0)
        info = get_executable_price("T1", "YES", 100.0, 0.50, exchange="polymarket", params=p)
        assert info.fees_est == pytest.approx(polymarket_fee(0.50, "YES"), abs=1e-7)

    def test_kalshi_fees_est_matches_kalshi_formula(self):
        """fees_est for exchange='kalshi' must equal kalshi_taker_fee."""
        p = _p(slippage_buffer_cents=0.0)
        info = get_executable_price("T1", "YES", 100.0, 0.50, exchange="kalshi", params=p)
        assert info.fees_est == pytest.approx(kalshi_taker_fee(0.50), abs=1e-7)

    def test_polymarket_no_side_fee_formula(self):
        """Polymarket NO fee = 0.02 * price (entry price of YES contract)."""
        p = _p(slippage_buffer_cents=0.0)
        info = get_executable_price("T1", "NO", 100.0, 0.50, exchange="polymarket", params=p)
        assert info.fees_est == pytest.approx(polymarket_fee(0.50, "NO"), abs=1e-7)

    def test_polymarket_exit_price_higher_than_kalshi(self):
        """
        Lower Polymarket fees → more exit proceeds → higher get_exit_price.
        """
        exit_poly  = get_exit_price(0.50, "YES", exchange="polymarket")
        exit_kalshi = get_exit_price(0.50, "YES", exchange="kalshi")
        assert exit_poly > exit_kalshi

    def test_exit_price_polymarket_yes_formula(self):
        """
        get_exit_price for exchange='polymarket' YES uses polymarket_fee.
        With zero slippage: result = price - polymarket_fee(price, YES).
        """
        p = _p(slippage_buffer_cents=0.0)
        result = get_exit_price(0.60, "YES", exchange="polymarket", params=p)
        expected = 0.60 - polymarket_fee(0.60, "YES")
        assert result == pytest.approx(expected, abs=1e-7)


# ─────────────────────────────────────────────────────────────────────────────
# BUG 2: YES-side MTM must divide size_usd by entry to get contract count
# ─────────────────────────────────────────────────────────────────────────────

class TestYesSideMTM:
    """The YES branch must compute contracts = size_usd / entry before MTM."""

    def test_yes_loss_is_42_86(self):
        """
        entry=0.35, current=0.20, size_usd=100, side=YES
        contracts = 100/0.35 = 285.71
        mtm = 285.71 * (0.20 - 0.35) = -42.86
        Bug produces -15.00 instead.
        """
        conn = _conn_no_pnl()
        positions = [{"entry_price": 0.35, "current_price": 0.20, "size_usd": 100.0, "side": "YES"}]
        result = get_daily_loss(conn, positions)
        assert result["unrealized_loss"] == pytest.approx(42.857, abs=0.01)

    def test_yes_gain_contributes_no_loss(self):
        """When current > entry for YES, no unrealized loss."""
        conn = _conn_no_pnl()
        positions = [{"entry_price": 0.35, "current_price": 0.50, "size_usd": 100.0, "side": "YES"}]
        result = get_daily_loss(conn, positions)
        assert result["unrealized_loss"] == pytest.approx(0.0, abs=1e-6)

    def test_yes_loss_uses_contract_count_not_size_directly(self):
        """
        entry=0.40, current=0.30, size_usd=100
        contracts = 100/0.40 = 250
        loss = 250 * 0.10 = 25.0  (not 100*0.10=10.0)
        """
        conn = _conn_no_pnl()
        positions = [{"entry_price": 0.40, "current_price": 0.30, "size_usd": 100.0, "side": "YES"}]
        result = get_daily_loss(conn, positions)
        assert result["unrealized_loss"] == pytest.approx(25.0, abs=0.01)

    def test_check_daily_loss_limit_also_fixed(self, monkeypatch):
        """
        check_daily_loss_limit uses the same MTM code. Verify it sees 42.86,
        which is enough to trigger a 4% limit on a $1000 bankroll.
        (Bug would compute only $15, which wouldn't trigger.)
        """
        monkeypatch.delenv("DAILY_LOSS_LIMIT", raising=False)
        from risk.guards import check_daily_loss_limit, DailyLossHalt
        conn = _conn_no_pnl()
        positions = [{"entry_price": 0.35, "current_price": 0.20, "size_usd": 100.0, "side": "YES"}]
        with pytest.raises(DailyLossHalt):
            check_daily_loss_limit(conn, positions, bankroll=1000.0, max_loss_pct=0.04)


# ─────────────────────────────────────────────────────────────────────────────
# BUG 3: market_price must be mid-price when both sides of book exist
# ─────────────────────────────────────────────────────────────────────────────

class TestMidPriceOrderbook:
    def test_midprice_when_both_sides(self, monkeypatch):
        """
        asks=[0.52], bids=[0.48] → market_price = (0.52+0.48)/2 = 0.50
        """
        from main import _attach_orderbooks
        import clients.polymarket_client as pc

        fake_ob = {
            "asks": [{"price": 0.52, "size": 200.0}],
            "bids": [{"price": 0.48, "size": 200.0}],
        }
        monkeypatch.setattr(pc, "fetch_clob_orderbook", lambda _token: fake_ob)

        market = {"exchange": "polymarket", "yes_token_id": "tok", "market_price": 0.55}
        _attach_orderbooks([market])
        assert market["market_price"] == pytest.approx(0.50, abs=1e-6)

    def test_midprice_falls_back_to_ask_when_no_bids(self, monkeypatch):
        """When only asks exist, best_ask is still used (unchanged behaviour)."""
        from main import _attach_orderbooks
        import clients.polymarket_client as pc

        fake_ob = {
            "asks": [{"price": 0.52, "size": 200.0}],
            "bids": [],
        }
        monkeypatch.setattr(pc, "fetch_clob_orderbook", lambda _token: fake_ob)

        market = {"exchange": "polymarket", "yes_token_id": "tok", "market_price": 0.55}
        _attach_orderbooks([market])
        assert market["market_price"] == pytest.approx(0.52, abs=1e-6)

    def test_midprice_wide_spread(self, monkeypatch):
        """
        Spread 0.40/0.60 → mid = 0.50.  Spread must still produce sensible mid.
        """
        from main import _attach_orderbooks
        import clients.polymarket_client as pc

        fake_ob = {
            "asks": [{"price": 0.60, "size": 100.0}],
            "bids": [{"price": 0.40, "size": 100.0}],
        }
        monkeypatch.setattr(pc, "fetch_clob_orderbook", lambda _token: fake_ob)

        market = {"exchange": "polymarket", "yes_token_id": "tok", "market_price": 0.65}
        _attach_orderbooks([market])
        assert market["market_price"] == pytest.approx(0.50, abs=1e-6)
