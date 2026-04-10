"""Tests that learned correlations flow from DB into VaR calculations."""
import sqlite3
import pytest
from datetime import datetime, timezone

from risk.guards import _pairwise_temp_corr, estimate_portfolio_var95


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("""
        CREATE TABLE correlation_matrix (
            city_a TEXT NOT NULL,
            city_b TEXT NOT NULL,
            correlation REAL NOT NULL,
            sample_size INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (city_a, city_b)
        )
    """)
    conn.commit()
    return conn


def _insert_corr(conn, city_a, city_b, correlation, sample_size=50):
    conn.execute(
        "INSERT OR REPLACE INTO correlation_matrix VALUES (?,?,?,?,?)",
        (city_a, city_b, correlation, sample_size, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


class TestCorrelationVarPath:
    def test_pairwise_returns_db_correlation_with_conn(self):
        conn = _make_conn()
        _insert_corr(conn, "NYC", "BOS", 0.95, sample_size=50)
        a = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100}
        b = {"city": "BOS", "side": "YES", "market_type": "above", "size_usd": 100}
        corr = _pairwise_temp_corr(a, b, conn=conn)
        assert abs(corr - 0.95) < 0.01, f"Expected 0.95 from DB, got {corr}"

    def test_pairwise_falls_back_without_conn(self):
        """Without conn, falls back to static cluster-based correlation."""
        a = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100}
        b = {"city": "BOS", "side": "YES", "market_type": "above", "size_usd": 100}
        corr = _pairwise_temp_corr(a, b, conn=None)
        # Should be static same_cluster_corr (default), not 0.95
        assert corr != 0.95

    def test_pairwise_respects_min_sample_size(self):
        """DB row with sample_size < 30 should be ignored (falls back to static)."""
        conn = _make_conn()
        _insert_corr(conn, "NYC", "BOS", 0.95, sample_size=10)  # below threshold
        a = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100}
        b = {"city": "BOS", "side": "YES", "market_type": "above", "size_usd": 100}
        corr = _pairwise_temp_corr(a, b, conn=conn)
        assert corr != 0.95  # falls back to static

    def test_estimate_var_uses_db_correlation_when_conn_provided(self):
        """estimate_portfolio_var95 should produce different results with DB vs without."""
        conn = _make_conn()
        _insert_corr(conn, "NYC", "BOS", 0.0, sample_size=50)  # uncorrelated in DB
        positions = [
            {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100, "entry_price": 0.5},
            {"city": "BOS", "side": "YES", "market_type": "above", "size_usd": 100, "entry_price": 0.5},
        ]
        var_with_conn = estimate_portfolio_var95(positions, 1000.0, conn=conn)
        var_without = estimate_portfolio_var95(positions, 1000.0, conn=None)
        # With 0.0 DB correlation vs static same_cluster_corr, VaR should differ
        assert var_with_conn != var_without, "VaR should differ when DB corr != static corr"

    def test_pairwise_symmetric(self):
        """DB lookup should handle both (a,b) and (b,a) orderings."""
        conn = _make_conn()
        _insert_corr(conn, "BOS", "NYC", 0.80, sample_size=50)  # stored in reverse order
        a = {"city": "NYC", "side": "YES", "market_type": "above", "size_usd": 100}
        b = {"city": "BOS", "side": "YES", "market_type": "above", "size_usd": 100}
        corr = _pairwise_temp_corr(a, b, conn=conn)
        assert abs(corr - 0.80) < 0.01, f"Expected 0.80 (reverse lookup), got {corr}"
