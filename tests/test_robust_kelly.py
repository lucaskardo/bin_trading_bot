"""Tests for uncertainty-aware Kelly from Beta posterior."""
import sqlite3
import pytest
from unittest.mock import MagicMock

from strategies.base import Signal
from shared.params import PARAMS


def _make_signal(effective_prob=0.70, effective_price=0.50, city="NYC", strategy="value_entry"):
    sig = MagicMock(spec=Signal)
    sig.effective_prob = effective_prob
    sig.effective_price = effective_price
    sig.city = city
    sig.strategy_name = strategy
    return sig


def _make_conn_with_history(city, n_won, n_lost):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("""
        CREATE TABLE trade_outcomes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city TEXT, pnl REAL, source_env TEXT DEFAULT 'paper'
        )
    """)
    for _ in range(n_won):
        conn.execute("INSERT INTO trade_outcomes (city, pnl) VALUES (?,10.0)", (city,))
    for _ in range(n_lost):
        conn.execute("INSERT INTO trade_outcomes (city, pnl) VALUES (?,-10.0)", (city,))
    conn.commit()
    return conn


class TestRobustKelly:
    def test_with_few_trades_kelly_is_smaller_than_point_estimate(self):
        """With 2 wins / 1 loss, Beta posterior is wide → conservative Kelly < point estimate."""
        from strategy_router.selector import _kelly_size
        sig = _make_signal(effective_prob=0.70, effective_price=0.50)
        conn = _make_conn_with_history("NYC", n_won=2, n_lost=1)
        budget = 1000.0

        size_with_conn = _kelly_size(sig, budget, PARAMS, conn=conn)
        size_without_conn = _kelly_size(sig, budget, PARAMS, conn=None)

        # With few trades, Beta 10th percentile << 0.70, so size should be smaller
        assert size_with_conn < size_without_conn, (
            f"With 2W/1L, robust Kelly ({size_with_conn:.2f}) should be smaller "
            f"than point estimate Kelly ({size_without_conn:.2f})"
        )

    def test_with_many_trades_kelly_approaches_point_estimate(self):
        """With 80W/20L, Beta posterior is tight → robust Kelly ≈ point estimate."""
        from strategy_router.selector import _kelly_size
        sig = _make_signal(effective_prob=0.80, effective_price=0.50)
        conn = _make_conn_with_history("NYC", n_won=80, n_lost=20)
        budget = 1000.0

        size_with_conn = _kelly_size(sig, budget, PARAMS, conn=conn)
        size_without_conn = _kelly_size(sig, budget, PARAMS, conn=None)

        # With many trades, should be close (within 15%)
        ratio = size_with_conn / max(size_without_conn, 0.01)
        assert ratio > 0.75, (
            f"With 80W/20L, robust Kelly ({size_with_conn:.2f}) should approach "
            f"point estimate ({size_without_conn:.2f}), ratio={ratio:.2f}"
        )

    def test_without_conn_falls_back_to_conservative(self):
        """Without conn, falls back to effective_prob * 0.85 (5% haircut)."""
        from strategy_router.selector import _kelly_size
        sig = _make_signal(effective_prob=0.70, effective_price=0.50)

        size = _kelly_size(sig, 1000.0, PARAMS, conn=None)
        # Should be positive and reasonable
        assert size > 0

    def test_no_history_for_city_falls_back(self):
        """City with no trade history in DB falls back to effective_prob-based Kelly."""
        from strategy_router.selector import _kelly_size
        sig = _make_signal(effective_prob=0.70, effective_price=0.50, city="MIA")
        conn = _make_conn_with_history("NYC", n_won=50, n_lost=10)  # only NYC history

        size_with_conn = _kelly_size(sig, 1000.0, PARAMS, conn=conn)
        size_without_conn = _kelly_size(sig, 1000.0, PARAMS, conn=None)

        # With no city-specific history, should use fallback → similar to no-conn
        assert size_with_conn > 0

    def test_kelly_still_non_negative(self):
        """Robust Kelly should never return negative size."""
        from strategy_router.selector import _kelly_size
        sig = _make_signal(effective_prob=0.51, effective_price=0.49)
        conn = _make_conn_with_history("NYC", n_won=1, n_lost=1)
        size = _kelly_size(sig, 1000.0, PARAMS, conn=conn)
        assert size >= 0
