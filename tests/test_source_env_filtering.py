"""Tests: source_env firewall for learning loops.

Backtest rows (source_env='backtest') must be excluded from all learning functions.
Paper/live/NULL rows must be included.
"""
import pytest
from tests.helpers.factories import make_db, make_position, make_forecast, make_settlement


@pytest.fixture
def conn(tmp_path):
    return make_db(tmp_path)


def test_compute_accuracy_stats_excludes_backtest(conn):
    """compute_accuracy_stats should only count paper/live forecasts."""
    from learning.loops import compute_accuracy_stats

    make_settlement(conn, city="NYC", target_date="2026-05-01", actual_high_f=75.0)
    # Paper forecast — should be included
    make_forecast(conn, city="NYC", target_date="2026-05-01", model_name="GFS",
                  predicted_high_f=78.0, source_env="paper")
    # Backtest forecast — should be excluded
    make_forecast(conn, city="NYC", target_date="2026-05-01", model_name="ECMWF",
                  predicted_high_f=100.0, source_env="backtest")

    compute_accuracy_stats(conn, source_env='paper')

    rows = conn.execute("SELECT model_name, mae FROM accuracy_stats WHERE city='NYC'").fetchall()
    model_names = {r[0] for r in rows}
    # GFS should be included (paper); ECMWF (backtest) should be excluded
    assert "GFS" in model_names, "paper forecast should be included in accuracy stats"
    assert "ECMWF" not in model_names, "backtest forecast should be excluded from accuracy stats"


def test_compute_confidence_calibration_excludes_backtest(conn):
    """compute_confidence_calibration should only count paper/live positions."""
    from learning.loops import compute_confidence_calibration

    # Create a prediction
    conn.execute(
        """INSERT INTO predictions (ticker, city, target_date, fair_value, market_price,
           edge, confidence, created_at, source_env, is_shadow, strategy_name)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("MKT-001", "NYC", "2026-05-01", 0.6, 0.45, 0.15, 0.7,
         "2026-05-01T00:00:00+00:00", "paper", 0, "value_entry")
    )
    pred_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.commit()

    # Paper position — should contribute to calibration
    make_position(conn, city="NYC", status="WON", realized_pnl=0.5, source_env="paper")
    paper_pos_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute("UPDATE positions SET prediction_id=? WHERE id=?", (pred_id, paper_pos_id))

    # Backtest position — should NOT contribute
    conn.execute(
        """INSERT INTO predictions (ticker, city, target_date, fair_value, market_price,
           edge, confidence, created_at, source_env, is_shadow, strategy_name)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("MKT-002", "NYC", "2026-05-02", 0.6, 0.45, 0.15, 0.7,
         "2026-05-01T00:00:00+00:00", "backtest", 0, "value_entry")
    )
    bt_pred_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.commit()

    # Insert 60 backtest positions so they'd trigger calibration if not filtered
    for i in range(60):
        make_position(conn, city="NYC", status="LOST", realized_pnl=-0.5, source_env="backtest")
        bt_pos_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("UPDATE positions SET prediction_id=? WHERE id=?", (bt_pred_id, bt_pos_id))
    conn.commit()

    compute_confidence_calibration(conn, source_env='paper')

    # With only 1 paper position the calibration table should be empty (needs >= 50)
    rows = conn.execute("SELECT * FROM confidence_calibration").fetchall()
    assert len(rows) == 0, "calibration should not trigger from backtest-only data"


def test_evolve_params_excludes_backtest(conn):
    """evolve_params should not reach min_settlements when only backtest data exists."""
    from learning.loops import evolve_params
    from shared.params import PARAMS

    # Add only backtest positions (50 of them)
    for _ in range(55):
        make_position(conn, status="WON", realized_pnl=0.5, source_env="backtest")

    result = evolve_params(conn, PARAMS, min_settlements=50, source_env='paper')
    # Should return unchanged params (no paper data → n_settlements == 0 < 50)
    assert result is PARAMS, "params should be unchanged when only backtest data exists"


def test_knowledge_store_win_rate_excludes_backtest(conn):
    """KnowledgeStore._load_win_rates should exclude backtest positions."""
    from learning.knowledge_store import KnowledgeStore

    # Add 10 paper WON positions
    for _ in range(10):
        make_position(conn, city="NYC", status="WON", realized_pnl=0.5, source_env="paper")

    # Add 10 backtest LOST positions — should not affect win rate
    for _ in range(10):
        make_position(conn, city="NYC", status="LOST", realized_pnl=-0.5, source_env="backtest")

    ks = KnowledgeStore(conn, source_env='paper')
    win_rate = ks.city_win_rate("NYC")
    # Should be 1.0 (10 WON / 10 total paper), not 0.5 (if backtest mixed in)
    assert win_rate > 0.9, f"Expected win_rate ~1.0 from paper data, got {win_rate}"


def test_collect_forecast_residuals_excludes_backtest(conn):
    """collect_forecast_residuals should only process paper/live forecasts."""
    from learning.loops import collect_forecast_residuals

    make_settlement(conn, city="NYC", target_date="2026-05-01", actual_high_f=75.0)
    # Paper forecast
    paper_fc_id = make_forecast(conn, city="NYC", target_date="2026-05-01",
                                model_name="GFS", predicted_high_f=78.0, source_env="paper")
    # Backtest forecast
    bt_fc_id = make_forecast(conn, city="NYC", target_date="2026-05-01",
                             model_name="ECMWF", predicted_high_f=100.0, source_env="backtest")

    collect_forecast_residuals(conn, source_env='paper')

    residuals = conn.execute(
        "SELECT forecast_id, source_env FROM forecast_residuals WHERE city='NYC'"
    ).fetchall()
    forecast_ids = {r[0] for r in residuals}

    assert paper_fc_id in forecast_ids, "paper forecast residual should be stored"
    assert bt_fc_id not in forecast_ids, "backtest forecast residual should not be stored"
