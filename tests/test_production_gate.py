"""Tests for scripts/production_gate.py — gate-level unit tests."""
import sqlite3
import os
import pytest
from pathlib import Path
from tests.helpers.factories import make_db, make_position, make_forecast, make_settlement


@pytest.fixture
def db_path(tmp_path):
    """Return a valid paper DB path for gate tests."""
    conn = make_db(tmp_path)
    # Set up portfolio row
    conn.execute("UPDATE portfolio SET bankroll=1000.0, cash_available=1000.0 WHERE id=1")
    conn.commit()
    conn.close()
    return str(tmp_path / "test.db")


def _load_gate(name):
    """Import a gate check function by name."""
    import scripts.production_gate as pg
    return getattr(pg, name)


def test_check_4_insufficient_data_passes(db_path):
    """check_4 should return PASS with INSUFFICIENT_DATA status when < 10 paper trades."""
    check_fn = _load_gate("check_4_settlement_count")
    name, passed, detail, status = check_fn(db_path)
    assert passed is True
    assert status == "INSUFFICIENT_DATA"


def test_check_4_excludes_backtest(db_path):
    """check_4 should not count backtest positions."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    # Add 200+ backtest positions — should not count
    for i in range(210):
        conn.execute(
            "INSERT INTO positions (ticker, city, target_date, side, size_usd, entry_price, "
            "status, realized_pnl, source_env, strategy_name, opened_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"MKT-{i}", "NYC", "2026-05-01", "YES", 50.0, 0.45,
             "WON", 0.5, "backtest", "value_entry",
             "2026-05-01T00:00:00+00:00", "2026-05-01T00:00:00+00:00")
        )
    conn.commit()
    conn.close()

    check_fn = _load_gate("check_4_settlement_count")
    name, passed, detail, status = check_fn(db_path)
    # Should still be INSUFFICIENT_DATA (backtest rows excluded)
    assert status == "INSUFFICIENT_DATA" or "0/200" in detail


def test_check_5_insufficient_data_passes(db_path):
    """check_5 should return PASS with INSUFFICIENT_DATA status when < 20 paper trades."""
    check_fn = _load_gate("check_5_win_rate")
    name, passed, detail, status = check_fn(db_path)
    assert passed is True
    assert status == "INSUFFICIENT_DATA"


def test_check_6_insufficient_data_passes(db_path):
    """check_6 should return PASS with INSUFFICIENT_DATA status when < 20 trades."""
    check_fn = _load_gate("check_6_sharpe")
    name, passed, detail, status = check_fn(db_path)
    assert passed is True
    assert status == "INSUFFICIENT_DATA"


def test_check_16_bankroll_floor_pass(db_path):
    """check_16 should pass when bankroll >= 500."""
    check_fn = _load_gate("check_16_bankroll_floor")
    name, passed, detail, status = check_fn(db_path)
    assert passed is True
    assert "1000" in detail


def test_check_16_bankroll_floor_fail(db_path):
    """check_16 should fail when bankroll < 500."""
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE portfolio SET bankroll=100.0, cash_available=100.0 WHERE id=1")
    conn.commit()
    conn.close()

    check_fn = _load_gate("check_16_bankroll_floor")
    name, passed, detail, status = check_fn(db_path)
    assert passed is False
    assert status == "FAIL"
    assert "100" in detail


def test_check_17_forecast_freshness_no_forecasts_passes(db_path):
    """check_17 should return PASS with INSUFFICIENT_DATA status when no forecasts exist."""
    check_fn = _load_gate("check_17_forecast_freshness")
    name, passed, detail, status = check_fn(db_path)
    assert passed is True
    assert status == "INSUFFICIENT_DATA"


def test_check_17_forecast_freshness_fresh(db_path):
    """check_17 should pass when newest forecast is recent."""
    from datetime import datetime, timezone
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO forecasts (city, target_date, model_name, predicted_high_f, "
        "run_id, source_url, fetched_at, source_env) VALUES (?,?,?,?,?,?,?,?)",
        ("NYC", "2026-06-01", "GFS", 75.0, "run1", "test://", now, "paper")
    )
    conn.commit()
    conn.close()

    check_fn = _load_gate("check_17_forecast_freshness")
    name, passed, detail, status = check_fn(db_path)
    assert passed is True


def test_check_15_provider_health_no_history_passes(db_path):
    """check_15 should return PASS with INSUFFICIENT_DATA status when no cycle history."""
    check_fn = _load_gate("check_15_provider_health")
    name, passed, detail, status = check_fn(db_path)
    assert isinstance(passed, bool)
    assert passed is True
