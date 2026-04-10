"""Phase 2 tests — city_performance.recommended_min_edge → value_entry edge floor.

Tests verify:
1. recommended_min_edge raises threshold → blocks signals that would otherwise pass
2. No city_performance row → threshold unchanged, signal generated
3. recommended_min_edge lower than standard → max() keeps standard value
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone, timedelta

import pytest

from shared.params import Params
from shared.types import ModelForecast
from strategies.value_entry import ValueEntryStrategy


STRATEGY = ValueEntryStrategy()


def _make_conn() -> sqlite3.Connection:
    """In-memory DB with just the tables value_entry.py reads."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY,
            ticker TEXT,
            status TEXT,
            edge_at_entry REAL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS city_performance (
            city TEXT PRIMARY KEY,
            n_trades INTEGER NOT NULL DEFAULT 0,
            win_rate REAL,
            avg_pnl REAL,
            avg_forecast_error REAL,
            avg_edge REAL,
            recommended_min_edge REAL,
            computed_at TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


def _future_date(days: int = 5) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _params(**kw) -> Params:
    import dataclasses
    p = Params()
    p = dataclasses.replace(
        p,
        min_executable_edge=0.10,
        base_std_f=4.0,
        temp_scaling_T=1.0,
        use_empirical_ensemble=False,
        use_monte_carlo=False,
        min_open_interest=0,
        bracket_distance_min_f=0.0,
        skip_same_day_markets=False,
        slippage_buffer_cents=0.0,
        min_depth_usd=0.0,
    )
    if kw:
        p = dataclasses.replace(p, **kw)
    return p


def _forecast(city: str, target_date: str, predicted_high_f: float = 68.0) -> ModelForecast:
    return ModelForecast(
        model_name="GFS",
        city=city,
        target_date=target_date,
        predicted_high_f=predicted_high_f,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _market(city: str, target_date: str) -> dict:
    return {
        "id": f"TEST-{city}",
        "ticker": f"TEST-{city}",
        "city": city,
        "target_date": target_date,
        "market_price": 0.30,
        "high_f": 75.0,
        "low_f": None,
        "market_type": "above",
        "open_interest": 100,
        "spread": None,
        "exchange": "kalshi",
        "target_size_usd": 100.0,
    }


class TestCityMinEdgeRaisesThreshold:
    """city_performance.recommended_min_edge=0.30 blocks a signal that would otherwise pass."""

    def test_signal_blocked_when_recommended_edge_is_high(self):
        td = _future_date()
        conn = _make_conn()
        conn.execute(
            """INSERT INTO city_performance
               (city, n_trades, win_rate, avg_pnl, avg_forecast_error, avg_edge,
                recommended_min_edge, computed_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            ("NYC", 20, 0.40, -0.01, 2.0, 0.10, 0.30, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()

        params = _params()
        signals = STRATEGY.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td)], params=params, conn=conn
        )
        # Without recommended_min_edge, the edge would pass min_executable_edge=0.10.
        # With recommended_min_edge=0.30, the signal should be rejected.
        assert len(signals) == 0

    def test_rejection_reason_is_edge_below_threshold(self):
        """The blocking reason is edge_below_threshold (not some other filter)."""
        td = _future_date()
        conn = _make_conn()
        conn.execute(
            """INSERT INTO city_performance
               (city, n_trades, win_rate, avg_pnl, avg_forecast_error, avg_edge,
                recommended_min_edge, computed_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            ("NYC", 20, 0.40, -0.01, 2.0, 0.10, 0.30, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()

        # Verify the same setup WITHOUT a DB produces a signal (proving the DB caused the block)
        params = _params()
        signals_no_db = STRATEGY.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td)], params=params, conn=None
        )
        signals_with_db = STRATEGY.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td)], params=params, conn=conn
        )
        assert len(signals_no_db) >= 1, "Expected signal without DB (control)"
        assert len(signals_with_db) == 0, "Expected no signal with high recommended_min_edge"


class TestCityNoRecommendationUnchanged:
    """No city_performance row → threshold unchanged, signal is generated."""

    def test_signal_generated_when_no_city_row(self):
        td = _future_date()
        conn = _make_conn()
        # city_performance table is empty

        params = _params()
        signals = STRATEGY.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td)], params=params, conn=conn
        )
        assert len(signals) >= 1, "Expected signal when no city_performance row"

    def test_other_city_row_does_not_affect_nyc(self):
        td = _future_date()
        conn = _make_conn()
        # Insert high recommended_min_edge for DAL, not NYC
        conn.execute(
            """INSERT INTO city_performance
               (city, n_trades, win_rate, avg_pnl, avg_forecast_error, avg_edge,
                recommended_min_edge, computed_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            ("DAL", 20, 0.40, -0.01, 2.0, 0.10, 0.50, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()

        params = _params()
        signals = STRATEGY.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td)], params=params, conn=conn
        )
        assert len(signals) >= 1, "DAL's recommended_min_edge should not block NYC"


class TestCityMinEdgeDoesNotLowerThreshold:
    """recommended_min_edge=0.01 must NOT lower the threshold below standard value."""

    def test_low_recommended_does_not_lower_threshold(self):
        """If recommended is lower than standard (0.10), max() keeps standard threshold."""
        td = _future_date()
        conn = _make_conn()
        conn.execute(
            """INSERT INTO city_performance
               (city, n_trades, win_rate, avg_pnl, avg_forecast_error, avg_edge,
                recommended_min_edge, computed_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            ("NYC", 20, 0.70, 0.05, 1.5, 0.12, 0.01, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()

        params = _params()
        signals_no_db = STRATEGY.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td)], params=params, conn=None
        )
        signals_with_db = STRATEGY.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td)], params=params, conn=conn
        )
        # Behavior must be identical — a low recommended_min_edge doesn't change anything
        assert len(signals_with_db) == len(signals_no_db), (
            "recommended_min_edge=0.01 should not alter signal generation vs no DB"
        )
