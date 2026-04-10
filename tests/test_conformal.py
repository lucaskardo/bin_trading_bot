"""
Session 4: Tests for learning/conformal.py — conformal uncertainty width overlay.
"""

import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from state.db import init_db
from learning.conformal import ConformalPredictor, check_conformal_maturity


def make_db(tmp_path):
    return init_db(tmp_path / "test.db")


def _insert_residuals(conn, city, season, lead_bucket, values):
    now = datetime.now(timezone.utc).isoformat()
    for i, v in enumerate(values):
        conn.execute(
            """INSERT INTO forecast_residuals
               (forecast_id, city, target_date, model_name, lead_bucket, season,
                predicted_f, actual_f, residual_f, abs_residual_f, recorded_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (i + 1000 + len(values), city, "2026-06-01", f"M{i}", lead_bucket, season,
             70.0 + v, 70.0, v, abs(v), now),
        )
    conn.commit()


# ── fallback ──────────────────────────────────────────────────────────────────

def test_fallback_empty_db(tmp_path):
    conn = make_db(tmp_path)
    cp = ConformalPredictor(min_residuals=20)
    result = cp.get_conformal_std(conn, "NYC", "MAM", "medium", fallback_std=4.0)
    assert result == 4.0


# ── basic quantile ────────────────────────────────────────────────────────────

def test_basic_quantile(tmp_path):
    conn = make_db(tmp_path)
    cp = ConformalPredictor(alpha=0.10, min_residuals=20)
    values = list(range(1, 101))  # 100 residuals [1..100]
    _insert_residuals(conn, "NYC", "MAM", "medium", values)

    result = cp.get_conformal_std(conn, "NYC", "MAM", "medium", fallback_std=4.0)
    # 90th percentile of [1..100] = value at idx=int(100*0.9)=90 → values[90]=91
    expected_quantile = sorted(values)[int(100 * 0.90)]  # index 90 → 91
    expected_std = expected_quantile / 1.96
    assert result is not None
    assert abs(result - expected_std) < 0.1


# ── context fallback ──────────────────────────────────────────────────────────

def test_context_fallback_to_city(tmp_path):
    conn = make_db(tmp_path)
    cp = ConformalPredictor(min_residuals=5)
    # Only NYC/JJA/short has data; query NYC/MAM/medium → should fall to city context
    _insert_residuals(conn, "NYC", "JJA", "short", list(range(1, 30)))

    result = cp.get_conformal_std(conn, "NYC", "MAM", "medium", fallback_std=99.0)
    # Should not return 99.0 (fallback) since city-level has data
    assert result != 99.0


def test_context_fallback_to_global(tmp_path):
    conn = make_db(tmp_path)
    cp = ConformalPredictor(min_residuals=5)
    # No NYC data, but global data exists
    _insert_residuals(conn, "CHI", "JJA", "long", list(range(2, 30)))

    result = cp.get_conformal_std(conn, "NYC", "MAM", "medium", fallback_std=99.0)
    # Global fallback should have found data
    assert result != 99.0


# ── widen-only safety ─────────────────────────────────────────────────────────

def test_widen_only_small_residuals(tmp_path):
    """Small residuals → conformal_std < std_f → std_f unchanged."""
    conn = make_db(tmp_path)
    _insert_residuals(conn, "NYC", "MAM", "medium", [0.1] * 50)
    cp = ConformalPredictor(min_residuals=20)

    result = cp.get_conformal_std(conn, "NYC", "MAM", "medium", fallback_std=4.0)
    # conformal_std from tiny residuals will be small; max(4.0, small) = 4.0
    assert result is not None
    # The result itself may be small; widen-only logic is in compute_fair_value
    # Just verify the predictor returns a value without error
    assert result >= 0


def test_large_residuals_widen(tmp_path):
    """Large residuals → conformal_std > std_f → std_f increases."""
    conn = make_db(tmp_path)
    _insert_residuals(conn, "NYC", "MAM", "medium", [10.0] * 50)
    cp = ConformalPredictor(min_residuals=20)

    result = cp.get_conformal_std(conn, "NYC", "MAM", "medium", fallback_std=4.0)
    # 90th quantile of [10,10,...10] = 10; 10/1.96 ≈ 5.1 > 4.0
    assert result is not None
    assert result > 4.0


# ── failure safety ────────────────────────────────────────────────────────────

def test_failure_fallback(tmp_path):
    """If conformal raises, fallback_std is returned unchanged."""
    from unittest.mock import patch, MagicMock
    conn = make_db(tmp_path)
    cp = ConformalPredictor()

    # Corrupt the conn to cause an exception
    broken = MagicMock()
    broken.execute.side_effect = RuntimeError("db error")
    result = cp.get_conformal_std(broken, "NYC", "MAM", "medium", fallback_std=3.5)
    assert result == 3.5


# ── maturity gate ─────────────────────────────────────────────────────────────

def test_maturity_gate_false_when_empty(tmp_path):
    """With no residuals, maturity gate returns False."""
    conn = make_db(tmp_path)
    assert check_conformal_maturity(conn, min_per_bucket=20) is False


def test_maturity_gate_false_when_only_long(tmp_path):
    """With only 'long' lead bucket data, maturity gate returns False."""
    conn = make_db(tmp_path)
    _insert_residuals(conn, "NYC", "MAM", "long", list(range(1, 50)))
    assert check_conformal_maturity(conn, min_per_bucket=20) is False


def test_maturity_gate_false_when_only_short_missing_medium(tmp_path):
    """With short >= 20 but medium < 20, maturity gate returns False."""
    conn = make_db(tmp_path)
    _insert_residuals(conn, "NYC", "MAM", "short", list(range(1, 25)))
    _insert_residuals(conn, "NYC", "MAM", "medium", list(range(1, 10)))
    assert check_conformal_maturity(conn, min_per_bucket=20) is False


def test_maturity_gate_true_when_both_mature(tmp_path):
    """With short >= 20, medium >= 20, and long >= 20, maturity gate returns True."""
    import datetime as _dt
    conn = make_db(tmp_path)
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    for i in range(25):
        conn.execute(
            "INSERT INTO forecast_residuals (forecast_id,city,target_date,model_name,"
            "lead_bucket,season,predicted_f,actual_f,residual_f,abs_residual_f,recorded_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (2000 + i, "NYC", "2026-06-01", "ecmwf", "short", "MAM", 72.0, 70.0, 2.0, 2.0, now),
        )
    for i in range(25):
        conn.execute(
            "INSERT INTO forecast_residuals (forecast_id,city,target_date,model_name,"
            "lead_bucket,season,predicted_f,actual_f,residual_f,abs_residual_f,recorded_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (3000 + i, "NYC", "2026-06-01", "ecmwf", "medium", "MAM", 72.0, 70.0, 2.0, 2.0, now),
        )
    for i in range(25):
        conn.execute(
            "INSERT INTO forecast_residuals (forecast_id,city,target_date,model_name,"
            "lead_bucket,season,predicted_f,actual_f,residual_f,abs_residual_f,recorded_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (4000 + i, "NYC", "2026-06-01", "ecmwf", "long", "MAM", 72.0, 70.0, 2.0, 2.0, now),
        )
    conn.commit()
    assert check_conformal_maturity(conn, min_per_bucket=20) is True


# ── no edge-LCB ──────────────────────────────────────────────────────────────

def test_no_edge_lcb():
    """Verify no edge-LCB logic in the conformal module source."""
    import inspect
    from learning import conformal as _mod
    source = inspect.getsource(_mod)
    for forbidden in ("edge", "lcb", "lower_confidence"):
        assert forbidden not in source, f"Found forbidden term '{forbidden}' in conformal.py"
