"""
Session 5: Tests for learning/contextual_weights.py.
"""

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from state.db import init_db
from learning.contextual_weights import compute_contextual_weights, get_contextual_weights


def make_db(tmp_path):
    return init_db(tmp_path / "test.db")


def _insert_residuals(conn, city, model_name, season, lead_bucket, residuals):
    now = datetime.now(timezone.utc).isoformat()
    for i, r in enumerate(residuals):
        conn.execute(
            """INSERT INTO forecast_residuals
               (forecast_id, city, target_date, model_name, lead_bucket, season,
                predicted_f, actual_f, residual_f, abs_residual_f, recorded_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (abs(hash((city, model_name, season, lead_bucket, i))),
             city, "2026-06-01", model_name, lead_bucket, season,
             70.0 + r, 70.0, r, abs(r), now),
        )
    conn.commit()


# ── shrink-then-normalize ─────────────────────────────────────────────────────

def test_shrink_mse_then_normalize(tmp_path):
    """Weights must sum to 1 per (city, season, lead_bucket)."""
    conn = make_db(tmp_path)
    # Two models in same context
    for model, vals in [("GFS", [2.0] * 10), ("ECMWF", [4.0] * 10)]:
        _insert_residuals(conn, "NYC", model, "MAM", "medium", vals)

    compute_contextual_weights(conn)

    rows = conn.execute(
        "SELECT weight FROM contextual_model_weights "
        "WHERE city='NYC' AND season='MAM' AND lead_bucket='medium'"
    ).fetchall()
    assert len(rows) > 0
    total = sum(r[0] for r in rows)
    assert abs(total - 1.0) < 1e-9, f"Weights do not sum to 1: {total}"


# ── sentinel rows ─────────────────────────────────────────────────────────────

def test_sentinel_rows_created(tmp_path):
    conn = make_db(tmp_path)
    _insert_residuals(conn, "NYC", "GFS", "MAM", "medium", [2.0] * 10)
    compute_contextual_weights(conn)

    # season-level sentinel
    row1 = conn.execute(
        "SELECT weight FROM contextual_model_weights "
        "WHERE city='NYC' AND model_name='GFS' AND lead_bucket='__ALL__'"
    ).fetchone()
    assert row1 is not None

    # global sentinel
    row2 = conn.execute(
        "SELECT weight FROM contextual_model_weights "
        "WHERE city='NYC' AND model_name='GFS' AND season='__ALL__' AND lead_bucket='__ALL__'"
    ).fetchone()
    assert row2 is not None


def test_fallback_to_sentinel(tmp_path):
    conn = make_db(tmp_path)
    _insert_residuals(conn, "NYC", "GFS", "MAM", "medium", [2.0] * 10)
    compute_contextual_weights(conn)

    # Query a lead_bucket that doesn't exist → should fall back to __ALL__
    weights = get_contextual_weights(conn, "NYC", "MAM", "short")
    assert weights != {}  # sentinel found


def test_get_empty(tmp_path):
    conn = make_db(tmp_path)
    weights = get_contextual_weights(conn, "NYC", "MAM", "medium")
    assert weights == {}


# ── _weighted_consensus integration ──────────────────────────────────────────

def test_weighted_consensus_contextual(tmp_path):
    from core.forecaster import _weighted_consensus
    from shared.types import ModelForecast

    conn = make_db(tmp_path)
    _insert_residuals(conn, "NYC", "GFS", "JJA", "medium", [1.0] * 20)
    _insert_residuals(conn, "NYC", "ECMWF", "JJA", "medium", [5.0] * 20)
    compute_contextual_weights(conn)

    now = datetime.now(timezone.utc).isoformat()
    forecasts = [
        ModelForecast(model_name="GFS", city="NYC", target_date="2026-07-15",
                      predicted_high_f=80.0, fetched_at=now),
        ModelForecast(model_name="ECMWF", city="NYC", target_date="2026-07-15",
                      predicted_high_f=86.0, fetched_at=now),
    ]
    highs = [80.0, 86.0]
    from shared.params import Params
    import dataclasses
    params_on = dataclasses.replace(Params(), use_contextual_weights=True)
    result = _weighted_consensus(highs, forecasts, "NYC", conn,
                                 target_date="2026-07-15", lead_hours=20.0,
                                 params=params_on)
    # GFS has lower MSE → higher weight → result should be closer to 80
    assert result < 83.0, f"Expected closer to 80, got {result}"


def test_weighted_consensus_backward_compat(tmp_path):
    """Call without target_date should not error."""
    from core.forecaster import _weighted_consensus
    from shared.types import ModelForecast

    conn = make_db(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    forecasts = [
        ModelForecast(model_name="GFS", city="NYC", target_date="2026-07-15",
                      predicted_high_f=80.0, fetched_at=now),
    ]
    result = _weighted_consensus([80.0], forecasts, "NYC", conn)
    assert result == 80.0
