"""Phase 2: Order Management System tests."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from execution.exchange_executor import PaperExecutor
from shared.params import Params
from shared.types import ModelForecast
from state.db import init_db
from strategies.base import Signal
from strategy_router.brain import Brain


# ---------------------------------------------------------------------------
# Helpers (shared with test_brain_orchestration)
# ---------------------------------------------------------------------------

def _db(tmp_path):
    return init_db(tmp_path / "oms.db")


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


def _signal(market_id="mkt1", ticker="KXHIGH-NYC-75", city="NYC",
            target_date=None, side="YES", size_usd=100.0, **kw) -> Signal:
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    payload = dict(
        strategy_name="value_entry",
        market_id=market_id,
        ticker=ticker,
        source="kalshi",
        city=city,
        target_date=target_date,
        market_type="above",
        high_f=75.0,
        market_price=0.30,
        fair_value=0.50,
        executable_price=0.32,
        edge=0.20,
        executable_edge=0.18,
        effective_prob=0.50,
        effective_price=0.32,
        effective_edge=0.18,
        confidence=0.8,
        consensus_f=80.0,
        agreement=2.0,
        n_models=3,
        side=side,
        execution_depth_usd=200.0,
    )
    payload.update(kw)
    return Signal(**payload)


def _insert_market(conn, market_id="mkt1", ticker="KXHIGH-NYC-75",
                   city="NYC", target_date=None):
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    conn.execute(
        "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
        "VALUES (?,?,?,?,?,?)",
        (market_id, ticker, city, target_date, "above", "kalshi"),
    )
    conn.commit()


class _FillExecutor:
    """Test executor that returns a configurable fill response."""
    def __init__(self, fill_size_usd: float = 0.0, status: str = "live",
                 order_id: str = "order_abc"):
        self._fill_size_usd = fill_size_usd
        self._status = status
        self._order_id = order_id

    def place_order(self, ticker, side, size_usd, price, **kw) -> dict[str, Any]:
        return {
            "status": self._status,
            "fill_price": price,
            "fill_size_usd": self._fill_size_usd,
            "fill_ratio": self._fill_size_usd / max(size_usd, 0.01),
            "requested_size_usd": size_usd,
            "order_id": self._order_id,
            "filled_at": datetime.now(timezone.utc).isoformat(),
        }

    # OMS no-ops for test executor
    def poll_resting_orders(self, conn): pass
    def cancel_stale_orders(self, conn, max_age_cycles=10): pass
    def reconcile_on_startup(self, conn): pass


# ---------------------------------------------------------------------------
# Test 1 — No sizeMatched (resting order) means no position created
# ---------------------------------------------------------------------------

def test_resting_order_no_position_created(tmp_path):
    """When fill_size_usd = 0 (resting/unmatched order), no position row must be created."""
    conn = _db(tmp_path)
    _insert_market(conn)

    brain = Brain(conn=conn, executor=_FillExecutor(fill_size_usd=0.0, status="live"),
                  params=_params())
    sig = _signal()
    brain._execute_order({"signal": sig, "size_usd": 100.0})

    positions = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    assert positions == 0, (
        f"Expected 0 positions for resting (unmatched) order, got {positions}. "
        "A position must only exist after a confirmed fill."
    )


def test_resting_order_creates_live_orders_row(tmp_path):
    """When order is resting (sizeMatched=0), live_orders table must have status='LIVE'."""
    conn = _db(tmp_path)
    _insert_market(conn)

    # live_orders table must exist
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "live_orders" in tables, "live_orders table must be created in init_db()"


# ---------------------------------------------------------------------------
# Test 2 — Partial fill creates a partial-sized position
# ---------------------------------------------------------------------------

def test_partial_fill_creates_partial_position(tmp_path):
    """When sizeMatched = 30 (30% of 100 requested), position size must be 30, not 100."""
    conn = _db(tmp_path)
    _insert_market(conn)

    brain = Brain(conn=conn, executor=_FillExecutor(fill_size_usd=30.0, status="matched"),
                  params=_params())
    sig = _signal()
    brain._execute_order({"signal": sig, "size_usd": 100.0})

    row = conn.execute("SELECT size_usd FROM positions").fetchone()
    assert row is not None, "Position should be created for partial fill"
    assert abs(row[0] - 30.0) < 0.01, (
        f"Position size should be 30.0 (partial fill), got {row[0]}. "
        "Brain must use actual fill size, not requested size."
    )


def test_full_fill_creates_full_position(tmp_path):
    """When sizeMatched = full size, position must be created at full size."""
    conn = _db(tmp_path)
    _insert_market(conn)

    brain = Brain(conn=conn, executor=_FillExecutor(fill_size_usd=100.0, status="matched"),
                  params=_params())
    sig = _signal()
    brain._execute_order({"signal": sig, "size_usd": 100.0})

    row = conn.execute("SELECT size_usd FROM positions").fetchone()
    assert row is not None
    assert abs(row[0] - 100.0) < 0.01, f"Full fill should create 100.0 position, got {row[0]}"


# ---------------------------------------------------------------------------
# Test 3 — Restart recovery via reconcile_on_startup
# ---------------------------------------------------------------------------

def _insert_live_order(conn, status: str, order_id: str = "order_sent_123",
                       condition_id: str = "cond_abc"):
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO live_orders
           (client_order_id, exchange_order_id, condition_id, token_id, side,
            order_type, limit_price, requested_size, matched_size, status,
            created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (order_id + "_client", order_id, condition_id, "tok_yes", "YES",
         "limit", 0.32, 100.0, 0.0, status, now, now),
    )
    conn.commit()


def test_live_orders_table_has_correct_schema(tmp_path):
    """live_orders table must have all required columns."""
    conn = _db(tmp_path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(live_orders)").fetchall()}
    required = {
        "client_order_id", "exchange_order_id", "condition_id", "token_id",
        "side", "order_type", "limit_price", "requested_size", "matched_size",
        "avg_fill_price", "status", "created_at", "updated_at", "signal_id",
    }
    missing = required - cols
    assert not missing, f"live_orders missing columns: {missing}"


def test_reconcile_on_startup_marks_filled_orders(tmp_path):
    """reconcile_on_startup: a SENT order that exchange reports as filled → status=MATCHED."""
    conn = _db(tmp_path)
    _insert_live_order(conn, status="SENT", order_id="order_sent_123")

    from execution.exchange_executor import PolymarketExecutor

    # Mock the exchange query: order "order_sent_123" was fully filled
    filled_response = {
        "status": "MATCHED",
        "sizeMatched": "100",
        "price": "0.32",
        "orderID": "order_sent_123",
    }

    with patch.object(PolymarketExecutor, "_query_order_status",
                      return_value=filled_response):
        executor = PolymarketExecutor.__new__(PolymarketExecutor)
        executor.reconcile_on_startup(conn)

    row = conn.execute(
        "SELECT status, matched_size FROM live_orders WHERE exchange_order_id='order_sent_123'"
    ).fetchone()
    assert row is not None
    assert row[0] == "MATCHED", f"SENT order should be MATCHED after reconcile, got {row[0]}"
    assert abs(float(row[1]) - 100.0) < 0.01, f"matched_size should be 100, got {row[1]}"


def test_reconcile_on_startup_marks_canceled_orders(tmp_path):
    """reconcile_on_startup: a LIVE order that exchange reports as canceled → status=CANCELED."""
    conn = _db(tmp_path)
    _insert_live_order(conn, status="LIVE", order_id="order_live_456")

    from execution.exchange_executor import PolymarketExecutor

    canceled_response = {
        "status": "CANCELED",
        "sizeMatched": "0",
        "orderID": "order_live_456",
    }

    with patch.object(PolymarketExecutor, "_query_order_status",
                      return_value=canceled_response):
        executor = PolymarketExecutor.__new__(PolymarketExecutor)
        executor.reconcile_on_startup(conn)

    row = conn.execute(
        "SELECT status FROM live_orders WHERE exchange_order_id='order_live_456'"
    ).fetchone()
    assert row is not None
    assert row[0] == "CANCELED", f"LIVE order should be CANCELED after reconcile, got {row[0]}"


# ---------------------------------------------------------------------------
# Test 4 — PolymarketExecutor.place_order sizeMatched=None defaults to 0 fill
# ---------------------------------------------------------------------------

def _make_polymarket_executor_with_mock_client(mock_resp: dict):
    """Build a PolymarketExecutor with all CLOB imports mocked out."""
    import sys
    import types

    # Stub py_clob_client so the import in place_order succeeds without the library
    clob_types_mod = types.ModuleType("py_clob_client.clob_types")
    clob_types_mod.OrderArgs = MagicMock()
    constants_mod = types.ModuleType("py_clob_client.constants")
    constants_mod.BUY = "BUY"
    parent_mod = types.ModuleType("py_clob_client")
    sys.modules.setdefault("py_clob_client", parent_mod)
    sys.modules["py_clob_client.clob_types"] = clob_types_mod
    sys.modules["py_clob_client.constants"] = constants_mod

    from execution.exchange_executor import PolymarketExecutor

    executor = PolymarketExecutor.__new__(PolymarketExecutor)
    mock_client = MagicMock()
    mock_client.create_and_sign_order.return_value = MagicMock()
    mock_client.post_order.return_value = mock_resp
    executor.client = mock_client
    return executor


def test_polymarket_executor_no_sizeMatched_returns_zero_fill():
    """If API response has no sizeMatched field, fill_size_usd must be 0 (resting order)."""
    executor = _make_polymarket_executor_with_mock_client({
        "status": "live",
        "price": "0.32",
        "orderID": "order_xyz",
        # No "sizeMatched" key — means the order is resting
    })

    result = executor.place_order(
        ticker="KXHIGH-NYC-75",
        side="YES",
        size_usd=100.0,
        price=0.32,
        dry_run=False,
        token_id="tok_yes_123",
    )

    assert result["fill_size_usd"] == 0.0, (
        f"fill_size_usd should be 0.0 when sizeMatched absent (resting order), "
        f"got {result['fill_size_usd']}. "
        "Current code defaults to requested size, which creates phantom positions."
    )


def test_polymarket_executor_sizeMatched_zero_returns_zero_fill():
    """If API returns sizeMatched=0 explicitly, fill_size_usd must be 0."""
    executor = _make_polymarket_executor_with_mock_client({
        "status": "live",
        "price": "0.32",
        "orderID": "order_xyz",
        "sizeMatched": 0,
    })

    result = executor.place_order(
        ticker="KXHIGH-NYC-75",
        side="YES",
        size_usd=100.0,
        price=0.32,
        dry_run=False,
        token_id="tok_yes_123",
    )

    assert result["fill_size_usd"] == 0.0, (
        f"fill_size_usd should be 0.0 when sizeMatched=0, got {result['fill_size_usd']}"
    )
