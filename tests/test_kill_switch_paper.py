"""Phase 0 tests: kill switch paper mode + position sizing."""
import sqlite3
from unittest.mock import patch

import pytest


def _make_conn_with_trades(n_trades: int, pnl: float = 0.0) -> sqlite3.Connection:
    """In-memory DB with today's trades and PnL."""
    from datetime import date
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """CREATE TABLE positions (
            id INTEGER PRIMARY KEY,
            opened_at TEXT,
            closed_at TEXT,
            realized_pnl REAL
        )"""
    )
    today = date.today().isoformat()
    for i in range(n_trades):
        conn.execute(
            "INSERT INTO positions (opened_at, closed_at, realized_pnl) VALUES (?, ?, ?)",
            (f"{today}T12:00:00", f"{today}T13:00:00", pnl / max(n_trades, 1)),
        )
    conn.commit()
    return conn


def test_kill_switch_paper_ignores_trade_count():
    """Paper mode: 200 trades should NOT trigger kill switch."""
    from main import _check_kill_switch

    conn = _make_conn_with_trades(200, pnl=0.0)
    result = _check_kill_switch(conn, paper=True)
    assert result is None, f"Expected None, got: {result}"


def test_kill_switch_live_triggers_on_trade_count():
    """Live mode: 50 trades SHOULD trigger kill switch."""
    from main import _check_kill_switch

    conn = _make_conn_with_trades(50, pnl=0.0)
    result = _check_kill_switch(conn, paper=False)
    assert result is not None, "Expected kill reason, got None"
    assert "trade" in result.lower()


def test_paper_max_position_usd():
    """PAPER_PARAMS_OVERRIDES max_position_usd must be <= 100."""
    from main import PAPER_PARAMS_OVERRIDES

    val = PAPER_PARAMS_OVERRIDES.get("max_position_usd", 999)
    assert val <= 100, f"max_position_usd={val} exceeds 100"
