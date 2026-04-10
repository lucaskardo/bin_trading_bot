"""Tests for learned model weighting in core/forecaster.py (_weighted_consensus)."""
import sqlite3
import pytest
from unittest.mock import MagicMock

from core.forecaster import _weighted_consensus


def _make_conn_with_accuracy(city: str, model_maes: dict):
    """
    Build an in-memory DB with settlement_cache and forecasts tables
    so _weighted_consensus can compute per-model MAE.

    Each model gets its own date range to avoid cross-contamination
    in the settlement_cache join.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE settlement_cache (
            city TEXT, target_date TEXT, actual_high_f REAL
        );
        CREATE TABLE forecasts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city TEXT, target_date TEXT, model_name TEXT,
            predicted_high_f REAL, fetched_at TEXT, source_env TEXT
        );
    """)
    # Each model gets 6 unique dates to avoid settlement_cache duplication.
    # forecast predicted = 70, actual = 70 + mae → abs error = mae.
    # source_env=NULL so the trusted-source filter (IS NULL) includes these rows.
    offset = 0
    for model, mae in model_maes.items():
        for i in range(6):
            day = offset * 6 + i + 1  # unique day index
            date_str = f"2025-{(day // 28) + 1:02d}-{(day % 28) + 1:02d}"
            conn.execute(
                "INSERT INTO settlement_cache VALUES (?, ?, ?)",
                (city, date_str, 70.0 + mae),
            )
            conn.execute(
                "INSERT INTO forecasts (city, target_date, model_name, predicted_high_f, fetched_at, source_env) "
                "VALUES (?, ?, ?, ?, datetime('now'), NULL)",
                (city, date_str, model, 70.0),
            )
        offset += 1
    conn.commit()
    return conn


def _make_forecast(model_name: str, high_f: float):
    f = MagicMock()
    f.model_name = model_name
    return f


def test_weighted_consensus_favors_accurate_model():
    """
    Model A has MAE=1°F, Model B has MAE=5°F.
    Weighted consensus should be closer to Model A's temperature.

    Numeric check:
      w_A = 1/1 = 1.0, w_B = 1/5 = 0.2 → total = 1.2
      weighted = (1.0*80 + 0.2*70) / 1.2 = (80 + 14) / 1.2 = 94 / 1.2 = 78.33
      simple mean = (80 + 70) / 2 = 75.0
    """
    conn = _make_conn_with_accuracy("NYC", {"gfs": 1.0, "ecmwf": 5.0})
    highs = [80.0, 70.0]  # gfs=80, ecmwf=70
    forecasts = [_make_forecast("gfs", 80.0), _make_forecast("ecmwf", 70.0)]

    result = _weighted_consensus(highs, forecasts, "NYC", conn=conn)
    simple_mean = 75.0
    # Should be above simple mean (closer to accurate gfs=80)
    assert result > simple_mean, (
        f"Weighted consensus {result:.2f} should be > simple mean {simple_mean:.2f} "
        "when accurate model (gfs) is higher"
    )
    assert abs(result - 78.33) < 0.1, f"Expected ~78.33, got {result:.4f}"


def test_weighted_consensus_falls_back_to_equal():
    """
    When no accuracy data is available, falls back to simple mean.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE settlement_cache (city TEXT, target_date TEXT, actual_high_f REAL);
        CREATE TABLE forecasts (
            id INTEGER PRIMARY KEY, city TEXT, target_date TEXT,
            model_name TEXT, predicted_high_f REAL, fetched_at TEXT, source_env TEXT
        );
    """)
    conn.commit()  # empty tables — no accuracy data

    highs = [70.0, 80.0, 75.0]
    forecasts = [
        _make_forecast("gfs", 70.0),
        _make_forecast("ecmwf", 80.0),
        _make_forecast("icon", 75.0),
    ]
    result = _weighted_consensus(highs, forecasts, "NYC", conn=conn)
    expected = (70.0 + 80.0 + 75.0) / 3
    assert abs(result - expected) < 0.001, (
        f"With no accuracy data, expected simple mean {expected:.2f}, got {result:.2f}"
    )


def test_weighted_consensus_falls_back_when_conn_none():
    """Without a DB connection, falls back to simple mean."""
    highs = [70.0, 80.0]
    forecasts = [_make_forecast("gfs", 70.0), _make_forecast("ecmwf", 80.0)]
    result = _weighted_consensus(highs, forecasts, "NYC", conn=None)
    assert abs(result - 75.0) < 0.001, f"Expected 75.0, got {result}"


def test_weighted_consensus_single_model():
    """Single model: should return that model's value regardless of weights."""
    conn = _make_conn_with_accuracy("NYC", {"gfs": 2.0})
    highs = [72.5]
    forecasts = [_make_forecast("gfs", 72.5)]
    result = _weighted_consensus(highs, forecasts, "NYC", conn=conn)
    assert abs(result - 72.5) < 0.001
