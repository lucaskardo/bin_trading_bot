"""Tests for execution/calibration.py — hierarchical slippage estimation."""
import sqlite3
import pytest
from execution.calibration import (
    get_expected_slippage_cents,
    get_slippage_adjustment,
    compute_fill_quality_stats,
)


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("""
        CREATE TABLE execution_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city TEXT, side TEXT, slippage_cents REAL,
            spread_at_entry REAL, depth_at_entry REAL,
            source_env TEXT DEFAULT 'paper',
            recorded_at TEXT DEFAULT '2026-01-01T00:00:00+00:00'
        )
    """)
    conn.commit()
    return conn


def _insert_fills(conn, city, side, slippage_values, source_env="paper"):
    for v in slippage_values:
        conn.execute(
            "INSERT INTO execution_observations (city, side, slippage_cents, source_env) VALUES (?,?,?,?)",
            (city, side, v, source_env),
        )
    conn.commit()


class TestGetExpectedSlippageCents:
    def test_returns_none_with_empty_db(self):
        conn = _make_conn()
        assert get_expected_slippage_cents(conn, "NYC", "YES") is None

    def test_returns_none_insufficient_data(self):
        conn = _make_conn()
        _insert_fills(conn, "NYC", "YES", [1.0, 2.0])  # only 2 fills
        assert get_expected_slippage_cents(conn, "NYC", "YES", min_obs=5) is None

    def test_city_side_specific(self):
        conn = _make_conn()
        _insert_fills(conn, "NYC", "YES", [2.0] * 5)
        _insert_fills(conn, "NYC", "NO", [4.0] * 5)
        result = get_expected_slippage_cents(conn, "NYC", "YES", min_obs=5)
        assert result == pytest.approx(2.0)

    def test_falls_back_to_city(self):
        conn = _make_conn()
        # NYC/YES has only 2 fills; NYC overall has 10
        _insert_fills(conn, "NYC", "YES", [1.0, 2.0])
        _insert_fills(conn, "NYC", "NO", [3.0] * 8)
        result = get_expected_slippage_cents(conn, "NYC", "YES", min_obs=5)
        # Should fall back to city level (avg of all NYC)
        assert result is not None
        assert result > 0

    def test_falls_back_to_global(self):
        conn = _make_conn()
        # No NYC data; CHI has 10 fills
        _insert_fills(conn, "CHI", "YES", [1.5] * 10)
        result = get_expected_slippage_cents(conn, "NYC", "YES", min_obs=5)
        assert result == pytest.approx(1.5)

    def test_excludes_backtest_env(self):
        conn = _make_conn()
        # Only backtest fills — should be excluded
        _insert_fills(conn, "NYC", "YES", [99.0] * 10, source_env="backtest")
        result = get_expected_slippage_cents(conn, "NYC", "YES", min_obs=5)
        assert result is None


class TestGetSlippageAdjustment:
    def test_uses_param_when_no_data(self):
        conn = _make_conn()
        result = get_slippage_adjustment(conn, "NYC", "YES", param_slippage_cents=1.0)
        assert result == pytest.approx(1.0)

    def test_uses_observed_when_higher(self):
        conn = _make_conn()
        _insert_fills(conn, "NYC", "YES", [2.5] * 10)
        result = get_slippage_adjustment(conn, "NYC", "YES", param_slippage_cents=1.0)
        assert result == pytest.approx(2.5)  # observed > param

    def test_uses_param_when_observed_lower(self):
        """Never be more optimistic than the static param."""
        conn = _make_conn()
        _insert_fills(conn, "NYC", "YES", [0.5] * 10)  # observed lower than param
        result = get_slippage_adjustment(conn, "NYC", "YES", param_slippage_cents=1.0)
        assert result == pytest.approx(1.0)  # param wins


class TestComputeFillQualityStats:
    def test_empty_db(self):
        conn = _make_conn()
        stats = compute_fill_quality_stats(conn)
        assert stats["n_fills"] == 0

    def test_basic_stats(self):
        conn = _make_conn()
        conn.execute(
            "INSERT INTO execution_observations (city, side, slippage_cents, spread_at_entry, depth_at_entry)"
            " VALUES ('NYC','YES',1.0,0.02,500.0)"
        )
        conn.execute(
            "INSERT INTO execution_observations (city, side, slippage_cents, spread_at_entry, depth_at_entry)"
            " VALUES ('NYC','YES',3.0,0.04,400.0)"
        )
        conn.commit()
        stats = compute_fill_quality_stats(conn)
        assert stats["n_fills"] == 2
        assert stats["avg_slippage_cents"] == pytest.approx(2.0)
        assert stats["p90_slippage_cents"] is not None
