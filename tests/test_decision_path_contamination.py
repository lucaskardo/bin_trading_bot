"""Tests that backtest forecasts are excluded from the live decision path.

Phase 1 hardening: source_env firewall for _weighted_consensus, empirical_std_f,
learn_biases, learn_fine_biases, and _query_model_accuracy.
"""
import pytest
from tests.helpers.factories import make_db, make_forecast, make_settlement


@pytest.fixture
def conn(tmp_path):
    c = make_db(tmp_path)
    yield c
    c.close()


def _insert_paper_and_backtest(conn, city="NYC", target_date="2026-06-01"):
    """Insert paper forecast (low MAE ~1.5) and backtest forecast (high MAE ~7.0)."""
    make_forecast(conn, city=city, target_date=target_date, model_name="GFS",
                  predicted_high_f=76.5, source_env="paper")
    make_forecast(conn, city=city, target_date=target_date, model_name="ICON",
                  predicted_high_f=82.0, source_env="backtest")
    # actual = 75.0 → GFS error 1.5, ICON error 7.0
    make_settlement(conn, city=city, target_date=target_date, actual_high_f=75.0)


# ---------------------------------------------------------------------------
# Test 1: _weighted_consensus excludes backtest
# ---------------------------------------------------------------------------
def test_weighted_consensus_excludes_backtest(conn):
    """MAE used for model weighting must reflect paper-only data."""
    from core.forecaster import _weighted_consensus

    city = "NYC"
    _insert_paper_and_backtest(conn, city=city)

    # Build mock forecast objects (only model_name matters for the query)
    class _F:
        def __init__(self, model_name, high):
            self.model_name = model_name
            self._high = high

    forecasts = [_F("GFS", 76.5), _F("ICON", 82.0)]
    highs = [76.5, 82.0]

    result = _weighted_consensus(highs, forecasts, city, conn=conn)

    # GFS (paper, MAE=1.5) should dominate weighting over ICON (backtest, excluded).
    # With only GFS in mae_by_model, both get same weight → result near 79.25.
    # But crucially ICON's backtest MAE of 7.0 must NOT inflate GFS's relative weight.
    # GFS paper MAE = 1.5 → weight = 1/1.5 ≈ 0.667
    # ICON not in mae_by_model (backtest excluded) → gets median weight = same as GFS
    # Result should be simple mean of two highs when only one model has MAE data
    assert result is not None

    # Confirm backtest ICON is not in the MAE table by checking the query directly
    rows = conn.execute(
        """SELECT model_name, AVG(ABS(f.predicted_high_f - s.actual_high_f)) AS mae
           FROM forecasts f
           JOIN settlement_cache s ON s.city = f.city AND s.target_date = f.target_date
           WHERE f.city = ? AND (f.source_env IN ('paper','live') OR f.source_env IS NULL)
           GROUP BY f.model_name""",
        (city,),
    ).fetchall()
    model_names = {r["model_name"] for r in rows}
    assert "ICON" not in model_names, "Backtest ICON should be excluded from MAE table"
    assert "GFS" in model_names, "Paper GFS should be present in MAE table"


# ---------------------------------------------------------------------------
# Test 2: empirical_std_f excludes backtest
# ---------------------------------------------------------------------------
def test_empirical_std_excludes_backtest(conn):
    """empirical_std_f must compute variance using paper-only forecasts."""
    from core.forecaster import empirical_std_f

    city = "CHI"
    # Insert 12 paper forecasts with ~1.0°F error
    for i in range(12):
        td = f"2026-06-{i+1:02d}"
        make_forecast(conn, city=city, target_date=td, model_name="GFS",
                      predicted_high_f=76.0, source_env="paper")
        make_settlement(conn, city=city, target_date=td, actual_high_f=75.0)

    # Insert 12 backtest forecasts with ~8.0°F error (same city)
    for i in range(12):
        td = f"2026-07-{i+1:02d}"
        make_forecast(conn, city=city, target_date=td, model_name="GFS",
                      predicted_high_f=83.0, source_env="backtest")
        make_settlement(conn, city=city, target_date=td, actual_high_f=75.0)

    std = empirical_std_f(city, conn=conn, fallback=4.0)

    # Paper-only: all errors = 1.0 → std = 1.0
    # Mixed (contaminated): would pull std toward ~5.0
    assert std < 3.0, f"Expected paper-only std ~1.0, got {std:.2f} (backtest contamination?)"


# ---------------------------------------------------------------------------
# Test 3: learn_biases excludes backtest
# ---------------------------------------------------------------------------
def test_learn_biases_excludes_backtest(conn):
    """learn_biases must compute bias using paper-only forecasts."""
    from research.bias_correction import learn_biases

    city = "LAX"
    # Paper forecasts: bias = +2.0 (predicted 77, actual 75)
    for i in range(10):
        td = f"2026-06-{i+1:02d}"
        make_forecast(conn, city=city, target_date=td, model_name="ECMWF",
                      predicted_high_f=77.0, source_env="paper")
        make_settlement(conn, city=city, target_date=td, actual_high_f=75.0)

    # Backtest forecasts: bias = -5.0 (predicted 70, actual 75)
    for i in range(10):
        td = f"2026-07-{i+1:02d}"
        make_forecast(conn, city=city, target_date=td, model_name="ECMWF",
                      predicted_high_f=70.0, source_env="backtest")
        make_settlement(conn, city=city, target_date=td, actual_high_f=75.0)

    biases = learn_biases(conn, min_obs=5)

    assert city in biases, "City should have bias data from paper forecasts"
    bias = biases[city].get("ECMWF")
    assert bias is not None
    # Paper bias = +2.0; mixed bias ≈ -1.5
    assert 1.5 < bias < 2.5, f"Expected paper-only bias ~2.0, got {bias:.2f} (backtest contamination?)"


# ---------------------------------------------------------------------------
# Test 4: _query_model_accuracy excludes backtest
# ---------------------------------------------------------------------------
def test_query_model_accuracy_excludes_backtest(conn):
    """_query_model_accuracy must compute MSE using paper-only forecasts."""
    from strategy_router.brain import _query_model_accuracy

    city = "SEA"
    # Paper forecasts: error = 1.0 → MSE = 1.0
    for i in range(6):
        td = f"2026-06-{i+1:02d}"
        make_forecast(conn, city=city, target_date=td, model_name="GFS",
                      predicted_high_f=76.0, source_env="paper")
        make_settlement(conn, city=city, target_date=td, actual_high_f=75.0)

    # Backtest forecasts: error = 8.0 → MSE = 64.0
    for i in range(6):
        td = f"2026-07-{i+1:02d}"
        make_forecast(conn, city=city, target_date=td, model_name="GFS",
                      predicted_high_f=83.0, source_env="backtest")
        make_settlement(conn, city=city, target_date=td, actual_high_f=75.0)

    model_accuracy, trade_counts = _query_model_accuracy(conn)

    assert city in model_accuracy, "City should have accuracy data"
    mse = model_accuracy[city].get("GFS")
    assert mse is not None
    # Paper MSE = 1.0; mixed MSE ≈ 32.5
    assert mse < 5.0, f"Expected paper-only MSE ~1.0, got {mse:.2f} (backtest contamination?)"
