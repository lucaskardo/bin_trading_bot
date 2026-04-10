"""Tests for strategies/cross_city.py"""
import sqlite3
import pytest
from datetime import datetime, timezone, timedelta

from strategies.cross_city import CrossCityStrategy, _load_recent_settlements
from shared.params import PARAMS
from shared.types import ModelForecast


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE settlement_cache (
            city TEXT, target_date TEXT, actual_high_f REAL,
            PRIMARY KEY (city, target_date)
        );
        CREATE TABLE forecasts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city TEXT, target_date TEXT, model_name TEXT,
            predicted_high_f REAL, predicted_low_f REAL,
            confidence REAL, fetched_at TEXT
        );
        CREATE TABLE city_correlations (
            city_a TEXT, city_b TEXT, correlation REAL,
            PRIMARY KEY (city_a, city_b)
        );
    """)
    conn.commit()
    return conn


def _near_future() -> str:
    return (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%d")


def _recent_date() -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=12)).strftime("%Y-%m-%d")


def _make_forecast(city="PHI", high_f=72.0):
    return ModelForecast(
        city=city,
        target_date=_near_future(),
        model_name="gfs",
        predicted_high_f=high_f,
        predicted_low_f=60.0,
        confidence=0.8,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _make_market(city="PHI", high_f=75.0, market_price=0.45):
    return {
        "id": f"m-{city}",
        "ticker": f"TEST-{city}",
        "city": city,
        "target_date": _near_future(),
        "market_type": "above",
        "high_f": high_f,
        "low_f": None,
        "market_price": market_price,
        "exchange": "kalshi",
    }


def test_cross_city_shadow_by_default():
    """CrossCityStrategy.is_live must be False (shadow mode by default)."""
    strategy = CrossCityStrategy()
    assert strategy.is_live is False


def test_cross_city_signal_on_correlated_error():
    """
    NYC settles 5°F below forecast. PHI has r=0.8 with NYC.
    Strategy should generate a signal for PHI in the NO direction
    (market likely also runs warmer → our YES bet requires lower price,
    or in this case, actual was colder → bet NO).
    """
    conn = _make_conn()
    recent = _recent_date()

    # NYC settled 10°F colder than forecast (error = -10°F)
    # edge = 0.85 * 10 * 0.01 = 0.085 > min_edge(0.05)
    conn.execute("INSERT INTO settlement_cache VALUES ('NYC', ?, 60.0)", (recent,))
    conn.execute(
        "INSERT INTO forecasts (city, target_date, model_name, predicted_high_f, fetched_at) "
        "VALUES ('NYC', ?, 'gfs', 70.0, datetime('now'))",
        (recent,),
    )
    # High correlation NYC ↔ PHI
    conn.execute("INSERT INTO city_correlations VALUES ('NYC', 'PHI', 0.85)")
    conn.commit()

    strategy = CrossCityStrategy()
    forecasts = [_make_forecast(city="PHI", high_f=72.0)]
    market = _make_market(city="PHI", high_f=75.0, market_price=0.45)

    signals = strategy.generate_signals([market], forecasts, PARAMS, conn=conn)
    # Should produce at least one signal for PHI
    assert len(signals) >= 1, f"Expected signal for PHI, got {signals}"
    sig = signals[0]
    assert sig.city == "PHI"
    # Error was negative (colder than forecast) → should bet NO
    assert sig.side == "NO", f"Expected NO side for negative error, got {sig.side}"


def test_cross_city_no_signal_when_correlation_low():
    """
    NYC settles with large error but PHI correlation is 0.3 (below 0.7 threshold).
    No signal should be generated.
    """
    conn = _make_conn()
    recent = _recent_date()

    conn.execute("INSERT INTO settlement_cache VALUES ('NYC', ?, 60.0)", (recent,))
    conn.execute(
        "INSERT INTO forecasts (city, target_date, model_name, predicted_high_f, fetched_at) "
        "VALUES ('NYC', ?, 'gfs', 75.0, datetime('now'))",
        (recent,),
    )
    # Low correlation
    conn.execute("INSERT INTO city_correlations VALUES ('NYC', 'PHI', 0.30)")
    conn.commit()

    strategy = CrossCityStrategy()
    forecasts = [_make_forecast(city="PHI", high_f=72.0)]
    market = _make_market(city="PHI", high_f=75.0, market_price=0.45)

    signals = strategy.generate_signals([market], forecasts, PARAMS, conn=conn)
    assert len(signals) == 0, f"Low correlation must not produce a signal, got {signals}"


def test_cross_city_no_signal_when_error_small():
    """
    NYC settles only 2°F below forecast (below _MIN_SETTLEMENT_ERROR_F=3°F).
    No signal.
    """
    conn = _make_conn()
    recent = _recent_date()

    conn.execute("INSERT INTO settlement_cache VALUES ('NYC', ?, 68.0)", (recent,))
    conn.execute(
        "INSERT INTO forecasts (city, target_date, model_name, predicted_high_f, fetched_at) "
        "VALUES ('NYC', ?, 'gfs', 70.0, datetime('now'))",
        (recent,),
    )
    conn.execute("INSERT INTO city_correlations VALUES ('NYC', 'PHI', 0.85)")
    conn.commit()

    strategy = CrossCityStrategy()
    forecasts = [_make_forecast(city="PHI", high_f=72.0)]
    market = _make_market(city="PHI", high_f=75.0, market_price=0.45)

    signals = strategy.generate_signals([market], forecasts, PARAMS, conn=conn)
    assert len(signals) == 0, f"Small settlement error must not produce signal, got {signals}"


def test_cross_city_no_signal_without_conn():
    """No DB connection → no settlements → no signals."""
    strategy = CrossCityStrategy()
    forecasts = [_make_forecast(city="PHI")]
    market = _make_market(city="PHI")
    signals = strategy.generate_signals([market], forecasts, PARAMS, conn=None)
    assert signals == []
