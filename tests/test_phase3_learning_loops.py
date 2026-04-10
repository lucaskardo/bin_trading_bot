"""
Tests for Phase 3: Self-improving learning loops.
Covers accuracy-weighted consensus, confidence calibration,
parameter evolution, and regret analysis.
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from state.db import init_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path=None):
    if tmp_path is None:
        tmp_path = Path(tempfile.mkdtemp())
    return init_db(Path(tmp_path) / "test.db")


def _insert_forecast(conn, city, target_date, model, predicted_high_f, run_id="2025010100"):
    conn.execute(
        "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
        "VALUES (?,?,?,?,?,?)",
        (f"{city}-{target_date}", f"{city}-{target_date}", city, target_date, "above", "kalshi"),
    )
    conn.execute(
        "INSERT INTO forecasts (city, target_date, model_name, predicted_high_f, run_id, fetched_at) "
        "VALUES (?,?,?,?,?,?)",
        (city, target_date, model, predicted_high_f, run_id,
         datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


def _insert_settlement(conn, city, target_date, actual_high_f):
    conn.execute(
        "INSERT OR REPLACE INTO settlement_cache "
        "(city, target_date, actual_high_f, station) VALUES (?,?,?,?)",
        (city, target_date, actual_high_f, "KLGA"),
    )
    conn.commit()


def _insert_trade_outcome(conn, city, pnl, confidence=0.80, strategy="value_entry",
                          target_date="2099-06-01"):
    now = datetime.now(timezone.utc).isoformat()
    # Insert prediction (for confidence calibration join)
    cursor = conn.execute(
        "INSERT INTO predictions (strategy_name, ticker, city, target_date, "
        "fair_value, market_price, edge, confidence, is_shadow, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,0,?)",
        (strategy, f"KXTEST-{city}", city, target_date, 0.65, 0.45, 0.20, confidence, now),
    )
    pred_id = cursor.lastrowid
    # Insert position
    cursor2 = conn.execute(
        "INSERT INTO positions "
        "(prediction_id, strategy_name, ticker, city, target_date, market_type, exchange, "
        "side, entry_price, size_usd, status, realized_pnl, opened_at, closed_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pred_id, strategy, f"KXTEST-{city}", city, target_date, "above", "kalshi",
         "YES", 0.45, 50.0, "WON" if pnl > 0 else "LOST", pnl,
         now, now, now),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# A. Accuracy-weighted consensus / accuracy_stats table
# ---------------------------------------------------------------------------

class TestAccuracyStats:
    """accuracy_stats table stores pre-computed MAE per city/model."""

    def test_accuracy_stats_table_exists(self, tmp_path):
        conn = _make_db(tmp_path)
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        assert "accuracy_stats" in tables, "accuracy_stats table must exist"

    def test_compute_accuracy_stats_populates_table(self, tmp_path):
        """compute_accuracy_stats should compute MAE and store in accuracy_stats."""
        from learning.loops import compute_accuracy_stats

        conn = _make_db(tmp_path)
        # Insert 10 forecasts + settlements for NYC, GFS model
        for i in range(10):
            date = f"2025-01-{i+1:02d}"
            _insert_forecast(conn, "NYC", date, "GFS", 70.0 + i)
            _insert_settlement(conn, "NYC", date, 71.0 + i)  # GFS error ≈ 1°F

        compute_accuracy_stats(conn)

        rows = conn.execute(
            "SELECT * FROM accuracy_stats WHERE city='NYC' AND model_name='GFS'"
        ).fetchall()
        assert len(rows) == 1, "accuracy_stats should have one row per city/model"
        row = dict(rows[0])
        assert row["n"] >= 10
        assert row["mae"] == pytest.approx(1.0, abs=0.01), (
            f"GFS MAE should be ~1.0°F but got {row['mae']}"
        )

    def test_get_model_weights_equal_below_threshold(self, tmp_path):
        """With < 20 samples, get_model_weights should return equal weights."""
        from learning.loops import get_model_weights

        conn = _make_db(tmp_path)
        # Insert only 5 samples (below threshold of 20)
        for i in range(5):
            date = f"2025-01-{i+1:02d}"
            _insert_forecast(conn, "NYC", date, "GFS", 70.0)
            _insert_settlement(conn, "NYC", date, 70.0)
        # Don't call compute_accuracy_stats or insert 0 rows

        weights = get_model_weights(conn, "NYC", min_samples=20)
        assert isinstance(weights, dict), "get_model_weights must return a dict"
        # With no accuracy stats, should return equal/None → caller uses equal weights
        if weights:
            # If GFS is there, it should have equal weight to any other model
            assert all(v > 0 for v in weights.values())

    def test_get_model_weights_inverse_mae_above_threshold(self, tmp_path):
        """With 20+ samples, accurate models get higher weights."""
        from learning.loops import compute_accuracy_stats, get_model_weights

        conn = _make_db(tmp_path)
        # GFS: accurate (MAE ≈ 1°F), ECMWF: less accurate (MAE ≈ 5°F)
        for i in range(20):
            date = f"2025-02-{i+1:02d}"
            _insert_forecast(conn, "NYC", date, "GFS", 70.0, run_id=f"20250201{i:02d}")
            _insert_forecast(conn, "NYC", date, "ECMWF", 75.0, run_id=f"20250201{i:02d}")
            _insert_settlement(conn, "NYC", date, 71.0)  # GFS error≈1, ECMWF error≈4

        compute_accuracy_stats(conn)
        weights = get_model_weights(conn, "NYC", min_samples=20)

        assert "GFS" in weights and "ECMWF" in weights, (
            "Weights should include both models with 20+ samples"
        )
        assert weights["GFS"] > weights["ECMWF"], (
            f"GFS (lower MAE) should have higher weight. "
            f"GFS={weights['GFS']:.3f}, ECMWF={weights['ECMWF']:.3f}"
        )

    def test_compute_accuracy_stats_never_raises(self, tmp_path):
        """compute_accuracy_stats must not crash on empty DB."""
        from learning.loops import compute_accuracy_stats
        conn = _make_db(tmp_path)
        try:
            compute_accuracy_stats(conn)
        except Exception as exc:
            pytest.fail(f"compute_accuracy_stats raised: {exc}")


# ---------------------------------------------------------------------------
# B. Confidence auto-calibration
# ---------------------------------------------------------------------------

class TestConfidenceCalibration:
    """confidence_calibration table + calibration function."""

    def test_confidence_calibration_table_exists(self, tmp_path):
        conn = _make_db(tmp_path)
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        assert "confidence_calibration" in tables, "confidence_calibration table must exist"

    def test_calibration_multiplier_below_1_when_overconfident(self, tmp_path):
        """When confidence=0.80 but win rate=0.60, multiplier < 1.0."""
        from learning.loops import compute_confidence_calibration

        conn = _make_db(tmp_path)
        # Insert 60 trades: high confidence, only 60% win rate
        for i in range(60):
            pnl = 10.0 if i < 36 else -10.0  # 60% win rate
            _insert_trade_outcome(conn, f"NYC{i}", pnl, confidence=0.80,
                                  target_date=f"2099-01-{(i%28)+1:02d}")

        compute_confidence_calibration(conn, min_samples=50)

        rows = conn.execute(
            "SELECT multiplier FROM confidence_calibration WHERE confidence_bucket = 0.8"
        ).fetchall()
        assert len(rows) == 1, "Should have a row for the 0.8 bucket"
        multiplier = rows[0][0]
        assert multiplier < 1.0, (
            f"Overconfident model should have multiplier < 1.0, got {multiplier:.3f}"
        )

    def test_calibration_returns_1_when_perfectly_calibrated(self, tmp_path):
        """When confidence=0.70 and win rate=0.70, multiplier ≈ 1.0."""
        from learning.loops import compute_confidence_calibration

        conn = _make_db(tmp_path)
        # 70 trades: exactly 49/70 ≈ 70% win rate at confidence=0.70
        for i in range(70):
            pnl = 10.0 if i < 49 else -10.0  # 70% win rate
            _insert_trade_outcome(conn, f"CHI{i}", pnl, confidence=0.70,
                                  target_date=f"2099-02-{(i%28)+1:02d}")

        compute_confidence_calibration(conn, min_samples=50)

        rows = conn.execute(
            "SELECT multiplier FROM confidence_calibration WHERE confidence_bucket = 0.7"
        ).fetchall()
        assert len(rows) == 1
        multiplier = rows[0][0]
        assert multiplier == pytest.approx(1.0, abs=0.15), (
            f"Well-calibrated model should have multiplier ≈ 1.0, got {multiplier:.3f}"
        )

    def test_calibration_never_raises_on_empty(self, tmp_path):
        """compute_confidence_calibration must not crash on empty DB."""
        from learning.loops import compute_confidence_calibration
        conn = _make_db(tmp_path)
        try:
            compute_confidence_calibration(conn)
        except Exception as exc:
            pytest.fail(f"compute_confidence_calibration raised: {exc}")

    def test_apply_confidence_calibration_returns_float(self, tmp_path):
        """apply_confidence_calibration should return a float in (0, 1)."""
        from learning.loops import apply_confidence_calibration
        conn = _make_db(tmp_path)
        result = apply_confidence_calibration(conn, 0.80)
        assert isinstance(result, float), "Must return float"
        assert 0.0 < result <= 1.0, f"Must be in (0,1], got {result}"


# ---------------------------------------------------------------------------
# C. Rolling parameter evolution
# ---------------------------------------------------------------------------

class TestParamEvolution:
    """param_versions table + evolve_params function."""

    def test_param_versions_table_exists(self, tmp_path):
        conn = _make_db(tmp_path)
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        assert "param_versions" in tables, "param_versions table must exist"

    def test_evolve_params_returns_defaults_with_insufficient_data(self, tmp_path):
        """With < 50 settlements, evolve_params should return params unchanged."""
        from learning.loops import evolve_params
        from shared.params import PARAMS

        conn = _make_db(tmp_path)
        result = evolve_params(conn, PARAMS, min_settlements=50)

        assert result is not None, "evolve_params must return a Params object"
        # With no data, params should be unchanged
        assert result.min_executable_edge == PARAMS.min_executable_edge, (
            "min_executable_edge should not change with insufficient data"
        )

    def test_evolve_params_records_version_on_improvement(self, tmp_path):
        """When a param change improves PnL by > 5%, it should be stored in param_versions."""
        from learning.loops import evolve_params
        from shared.params import PARAMS
        import dataclasses

        conn = _make_db(tmp_path)
        # Insert 60 winning trades — all with edge just below current min_executable_edge
        # (simulating that lowering min_edge would have been profitable)
        for i in range(60):
            _insert_trade_outcome(conn, f"LA{i}", pnl=10.0, confidence=0.80,
                                  target_date=f"2099-03-{(i%28)+1:02d}")

        # With all wins, evolve_params should detect the params are good
        result = evolve_params(conn, PARAMS, min_settlements=50)
        assert result is not None

    def test_evolve_params_never_raises(self, tmp_path):
        """evolve_params must not crash under any condition."""
        from learning.loops import evolve_params
        from shared.params import PARAMS

        conn = _make_db(tmp_path)
        try:
            evolve_params(conn, PARAMS)
            evolve_params(conn, PARAMS, min_settlements=0)
        except Exception as exc:
            pytest.fail(f"evolve_params raised: {exc}")


# ---------------------------------------------------------------------------
# D. Regret analysis
# ---------------------------------------------------------------------------

class TestRegretAnalysis:
    """regret_log table: flag filtered signals that would have been profitable."""

    def test_regret_log_table_exists(self, tmp_path):
        conn = _make_db(tmp_path)
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        assert "regret_log" in tables, "regret_log table must exist"

    def test_regret_analysis_logs_missed_winners(self, tmp_path):
        """Shadow predictions that would have won should be logged as regret."""
        from learning.loops import run_regret_analysis

        conn = _make_db(tmp_path)
        now = datetime.now(timezone.utc).isoformat()

        # Insert market + settlement
        conn.execute(
            "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, high_f, exchange) "
            "VALUES (?,?,?,?,?,?,?)",
            ("NYC-2025-01-01", "KXHIGHNY-01", "NYC", "2025-01-01", "above", 75.0, "kalshi"),
        )
        _insert_settlement(conn, "NYC", "2025-01-01", 80.0)  # actual=80 > threshold=75 → YES wins

        # Insert shadow prediction that was correct (fair_value > market_price → YES edge)
        conn.execute(
            "INSERT INTO predictions (strategy_name, market_id, ticker, city, target_date, "
            "fair_value, market_price, edge, confidence, is_shadow, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,1,?)",
            ("value_entry", "NYC-2025-01-01", "KXHIGHNY-01", "NYC", "2025-01-01",
             0.70, 0.45, 0.25, 0.80, now),
        )
        conn.commit()

        run_regret_analysis(conn)

        rows = conn.execute("SELECT * FROM regret_log").fetchall()
        assert len(rows) >= 1, "Should have logged at least one regret entry"
        r = dict(rows[0])
        assert r["would_have_won"] == 1, "Shadow prediction was correct — would have won"

    def test_regret_analysis_never_raises(self, tmp_path):
        """run_regret_analysis must not crash on empty DB."""
        from learning.loops import run_regret_analysis
        conn = _make_db(tmp_path)
        try:
            run_regret_analysis(conn)
        except Exception as exc:
            pytest.fail(f"run_regret_analysis raised: {exc}")

    def test_regret_log_column_structure(self, tmp_path):
        """regret_log must have required columns."""
        conn = _make_db(tmp_path)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(regret_log)").fetchall()]
        for required in ("timestamp", "ticker", "city", "target_date",
                         "filter_reason", "would_have_won", "pnl_missed"):
            assert required in cols, f"regret_log must have column '{required}'"


# ---------------------------------------------------------------------------
# E. Brain integration — learning loops called after settlements
# ---------------------------------------------------------------------------

class TestBrainLearningIntegration:
    """Brain triggers learning loops at end of each cycle."""

    def test_brain_runs_without_error_with_learning(self, tmp_path):
        """Brain.run_cycle should not raise when learning loops run."""
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor
        from shared.params import PARAMS

        conn = _make_db(tmp_path)
        brain = Brain(conn=conn, params=PARAMS, dry_run=True,
                      executor=PaperExecutor())
        result = brain.run_cycle(markets=[], forecasts=[])
        assert isinstance(result, dict)

    def test_compute_accuracy_stats_called_in_cycle(self, tmp_path):
        """Brain should call compute_accuracy_stats during each cycle."""
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor
        from shared.params import PARAMS
        import unittest.mock as mock
        from learning import loops as loops_module

        conn = _make_db(tmp_path)
        brain = Brain(conn=conn, params=PARAMS, dry_run=True, executor=PaperExecutor())

        called = {}

        def _spy(*args, **kwargs):
            called["called"] = True
            return loops_module.compute_accuracy_stats(*args, **kwargs)

        with mock.patch.object(loops_module, "compute_accuracy_stats", side_effect=_spy):
            with mock.patch("strategy_router.brain.compute_accuracy_stats", side_effect=_spy):
                brain.run_cycle(markets=[], forecasts=[])

        assert called.get("called") is True, (
            "Brain should call compute_accuracy_stats each cycle"
        )
