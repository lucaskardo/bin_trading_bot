"""Tests for learning/regime_detector.py"""
import sqlite3
import pytest
from learning.regime_detector import WeatherRegimeDetector, Regime, detect_regime


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE forecasts (
            id INTEGER PRIMARY KEY,
            city TEXT,
            target_date TEXT,
            model TEXT,
            predicted_high_f REAL,
            fetched_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE accuracy_stats (
            id INTEGER PRIMARY KEY,
            city TEXT,
            model TEXT,
            predicted REAL,
            actual REAL,
            recorded_at TEXT
        )
    """)
    conn.commit()
    return conn


def test_regime_stable_when_low_spread():
    """When model spread < 2°F and errors < 2°F → STABLE regime."""
    conn = _make_conn()
    # Insert forecasts with low spread (models agree within 1°F)
    for i, (model, val) in enumerate([("gfs", 72.0), ("ecmwf", 72.5), ("icon", 72.3)]):
        conn.execute(
            "INSERT INTO forecasts (city, target_date, model, predicted_high_f, fetched_at) "
            "VALUES (?, date('now', '-1 day'), ?, ?, datetime('now'))",
            ("NYC", model, val),
        )
    # Insert accuracy_stats with low errors
    for i in range(10):
        conn.execute(
            "INSERT INTO accuracy_stats (city, model, predicted, actual) VALUES (?,?,?,?)",
            ("NYC", "gfs", 72.0, 72.5),  # error = 0.5°F
        )
    conn.commit()

    regime, overrides = detect_regime(conn)
    assert regime == Regime.STABLE
    # STABLE should lower bracket_distance
    assert "bracket_distance_min_f" in overrides
    assert overrides["bracket_distance_min_f"] < 2.0  # tighter than default 2.0


def test_regime_volatile_adjusts_kelly_down():
    """When model spread > 5°F → VOLATILE regime with lower Kelly."""
    conn = _make_conn()
    # Insert forecasts with high spread (std ~6.3°F: 60, 75, 70 → var≈39, std≈6.3)
    for model, val in [("gfs", 60.0), ("ecmwf", 75.0), ("icon", 70.0)]:
        conn.execute(
            "INSERT INTO forecasts (city, target_date, model, predicted_high_f, fetched_at) "
            "VALUES (?, date('now', '-1 day'), ?, ?, datetime('now'))",
            ("NYC", model, val),
        )
    conn.commit()

    regime, overrides = detect_regime(conn)
    assert regime == Regime.VOLATILE
    # VOLATILE must lower Kelly fraction
    assert "max_kelly_fraction" in overrides
    assert overrides["max_kelly_fraction"] < 0.15  # below the default 0.15
    # And raise min_edge
    assert "min_executable_edge" in overrides
    assert overrides["min_executable_edge"] > 0.05  # above default 0.05


def test_regime_detector_on_empty_db_returns_defaults():
    """With no data in DB, detector returns TRANSITIONAL with no overrides."""
    conn = _make_conn()
    regime, overrides = detect_regime(conn)
    assert regime == Regime.TRANSITIONAL
    assert overrides == {}


def test_regime_transitional_mid_range():
    """Spread ~2.9°F (between thresholds) → TRANSITIONAL, no overrides."""
    conn = _make_conn()
    # Spread ~2.9°F (std: 65,72,68.5 → var≈8.2, std≈2.86 → TRANSITIONAL)
    for model, val in [("gfs", 65.0), ("ecmwf", 72.0), ("icon", 68.5)]:
        conn.execute(
            "INSERT INTO forecasts (city, target_date, model, predicted_high_f, fetched_at) "
            "VALUES (?, date('now', '-1 day'), ?, ?, datetime('now'))",
            ("NYC", model, val),
        )
    # Low errors so we don't tip into VOLATILE via error channel
    for _ in range(5):
        conn.execute(
            "INSERT INTO accuracy_stats (city, model, predicted, actual) VALUES (?,?,?,?)",
            ("NYC", "gfs", 70.0, 71.5),  # 1.5°F error
        )
    conn.commit()

    regime, overrides = detect_regime(conn)
    assert regime == Regime.TRANSITIONAL
    assert overrides == {}


def test_regime_volatile_from_high_error():
    """Even with low model spread, high forecast error → VOLATILE."""
    conn = _make_conn()
    # Insert forecasts with tiny spread
    for model, val in [("gfs", 70.0), ("ecmwf", 70.3)]:
        conn.execute(
            "INSERT INTO forecasts (city, target_date, model, predicted_high_f, fetched_at) "
            "VALUES (?, date('now', '-1 day'), ?, ?, datetime('now'))",
            ("NYC", model, val),
        )
    # High errors > 4°F
    for _ in range(10):
        conn.execute(
            "INSERT INTO accuracy_stats (city, model, predicted, actual) VALUES (?,?,?,?)",
            ("NYC", "gfs", 70.0, 75.0),  # 5°F error
        )
    conn.commit()

    regime, overrides = detect_regime(conn)
    assert regime == Regime.VOLATILE
