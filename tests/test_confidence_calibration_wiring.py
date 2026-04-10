"""Phase 4 tests — confidence calibration wiring.

Tests verify:
1. compute_confidence_calibration is called in brain's learning loop
2. Calibration multiplier is applied to signal confidence in value_entry
3. Empty calibration table uses raw confidence
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock

import pytest

from shared.params import Params
from shared.types import ModelForecast
from state.db import init_db
from strategy_router.brain import Brain
from strategies.value_entry import ValueEntryStrategy


def _db(tmp_path):
    return init_db(tmp_path / "brain.db")


def _params(**kw) -> Params:
    import dataclasses
    p = Params()
    p = dataclasses.replace(
        p,
        base_std_f=4.0,
        temp_scaling_T=1.0,
        use_empirical_ensemble=False,
        use_monte_carlo=False,
        min_executable_edge=0.05,
        min_depth_usd=0.0,
        min_open_interest=0,
        bracket_distance_min_f=0.0,
        skip_same_day_markets=False,
    )
    if kw:
        p = dataclasses.replace(p, **kw)
    return p


def _future_date(days: int = 5) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _forecast(city: str = "NYC", target_date: str | None = None,
              predicted_high_f: float = 68.0) -> ModelForecast:
    if target_date is None:
        target_date = _future_date()
    return ModelForecast(
        model_name="GFS",
        city=city,
        target_date=target_date,
        predicted_high_f=predicted_high_f,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _market(city: str = "NYC", target_date: str | None = None) -> dict:
    if target_date is None:
        target_date = _future_date()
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


def _make_conn_with_calibration_table() -> sqlite3.Connection:
    """In-memory DB with the confidence_calibration table."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS confidence_calibration (
            confidence_bucket REAL PRIMARY KEY,
            actual_win_rate   REAL,
            trade_count       INTEGER,
            multiplier        REAL,
            computed_at       TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY, ticker TEXT, status TEXT, edge_at_entry REAL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS city_performance (
            city TEXT PRIMARY KEY, n_trades INTEGER NOT NULL DEFAULT 0,
            win_rate REAL, avg_pnl REAL, avg_forecast_error REAL,
            avg_edge REAL, recommended_min_edge REAL, computed_at TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


class TestCalibrationCalledInLearningLoop:
    """compute_confidence_calibration is called during brain's Step 8."""

    def test_calibration_called_in_cycle(self, tmp_path):
        conn = _db(tmp_path)
        brain = Brain(conn, params=_params(), dry_run=True)

        with patch("strategy_router.brain.compute_confidence_calibration") as mock_cal:
            brain.run_cycle(markets=[], forecasts=[])

        mock_cal.assert_called_once_with(conn, source_env='paper')


class TestCalibratedConfidenceAppliedToSignal:
    """Calibration multiplier 0.5 reduces signal confidence below raw (uncalibrated) value."""

    def test_calibration_reduces_confidence(self):
        conn = _make_conn_with_calibration_table()
        # Insert rows covering all confidence buckets with multiplier=0.5
        # This ensures the bucket matching the actual raw confidence gets reduced.
        now = datetime.now(timezone.utc).isoformat()
        for bucket in [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]:
            conn.execute(
                """INSERT INTO confidence_calibration
                   (confidence_bucket, actual_win_rate, trade_count, multiplier, computed_at)
                   VALUES (?,?,?,?,?)""",
                (bucket, bucket * 0.5, 60, 0.5, now),
            )
        conn.commit()

        td = _future_date()
        strategy = ValueEntryStrategy()
        params = _params(min_executable_edge=0.05, slippage_buffer_cents=0.0)

        # Control: uncalibrated confidence
        signals_raw = strategy.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td, 68.0)],
            params=params, conn=None,
        )
        # Calibrated: all buckets have multiplier=0.5 → confidence should be ~half
        signals_cal = strategy.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td, 68.0)],
            params=params, conn=conn,
        )

        assert len(signals_raw) >= 1, "Control: expected signal without calibration"
        assert len(signals_cal) >= 1, "Expected signal with calibration"

        raw_conf = signals_raw[0].confidence
        cal_conf = signals_cal[0].confidence
        assert cal_conf < raw_conf, (
            f"Calibration (multiplier=0.5) should reduce confidence: "
            f"raw={raw_conf:.3f}, calibrated={cal_conf:.3f}"
        )


class TestNoCalibraionDataUsesRaw:
    """Empty confidence_calibration table → raw confidence unchanged."""

    def test_empty_table_uses_raw_confidence(self):
        conn = _make_conn_with_calibration_table()
        # Table is empty — no calibration rows

        td = _future_date()
        strategy = ValueEntryStrategy()
        params = _params(min_executable_edge=0.05, slippage_buffer_cents=0.0)

        signals_no_conn = strategy.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td, 68.0)],
            params=params, conn=None,
        )
        signals_with_conn = strategy.generate_signals(
            [_market("NYC", td)], [_forecast("NYC", td, 68.0)],
            params=params, conn=conn,
        )

        assert len(signals_no_conn) >= 1, "Control: expected signal without conn"
        assert len(signals_with_conn) >= 1, "Expected signal with empty calibration table"

        # With empty calibration table, confidence should be unchanged
        assert signals_with_conn[0].confidence == pytest.approx(
            signals_no_conn[0].confidence, abs=0.001
        ), "Confidence should be identical when no calibration data exists"
