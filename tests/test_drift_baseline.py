"""Tests for data-driven drift baseline and calibration metric."""
import sqlite3
import pytest


def _make_conn_with_positions(n_won, n_lost, source_env="paper"):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("""
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            status TEXT,
            realized_pnl REAL,
            source_env TEXT
        )
    """)
    for i in range(n_won):
        conn.execute(
            "INSERT INTO positions (status, realized_pnl, source_env) VALUES ('WON', 10.0, ?)",
            (source_env,),
        )
    for i in range(n_lost):
        conn.execute(
            "INSERT INTO positions (status, realized_pnl, source_env) VALUES ('LOST', -10.0, ?)",
            (source_env,),
        )
    conn.commit()
    return conn


def _make_trade_outcomes_conn(trades):
    """trades: list of (pnl, fair_value_at_entry)"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("""
        CREATE TABLE trade_outcomes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pnl REAL,
            fair_value_at_entry REAL,
            source_env TEXT DEFAULT 'paper'
        )
    """)
    for pnl, fv in trades:
        conn.execute(
            "INSERT INTO trade_outcomes (pnl, fair_value_at_entry) VALUES (?,?)",
            (pnl, fv),
        )
    conn.commit()
    return conn


class TestDataDrivenBaseline:
    def test_returns_0_5_when_fewer_than_50_trades(self):
        from learning.drift_detector import _compute_baseline_win_rate
        conn = _make_conn_with_positions(n_won=10, n_lost=5)
        result = _compute_baseline_win_rate(conn, min_trades=50)
        assert result == 0.5

    def test_returns_actual_win_rate_with_sufficient_data(self):
        from learning.drift_detector import _compute_baseline_win_rate
        conn = _make_conn_with_positions(n_won=80, n_lost=20)
        result = _compute_baseline_win_rate(conn, min_trades=50)
        assert abs(result - 0.80) < 0.001

    def test_high_win_rate(self):
        from learning.drift_detector import _compute_baseline_win_rate
        conn = _make_conn_with_positions(n_won=95, n_lost=5)
        result = _compute_baseline_win_rate(conn, min_trades=50)
        assert abs(result - 0.95) < 0.001

    def test_excludes_backtest_env(self):
        from learning.drift_detector import _compute_baseline_win_rate
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("""
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT, realized_pnl REAL, source_env TEXT
            )
        """)
        # 95 won in backtest — should be excluded
        for _ in range(95):
            conn.execute("INSERT INTO positions VALUES (NULL,'WON',10.0,'backtest')")
        # 30 paper: 10 won, 20 lost
        for _ in range(10):
            conn.execute("INSERT INTO positions VALUES (NULL,'WON',10.0,'paper')")
        for _ in range(20):
            conn.execute("INSERT INTO positions VALUES (NULL,'LOST',-10.0,'paper')")
        conn.commit()
        result = _compute_baseline_win_rate(conn, min_trades=25)
        assert abs(result - (10 / 30)) < 0.001, "Should only count paper trades"


class TestCalibrationGap:
    def test_well_calibrated_small_gap(self):
        """Predicted edge ≈ observed win rate → small gap."""
        from learning.drift_detector import _compute_calibration_gap
        # 15 trades: 80% win (pnl>0), avg fair_value ≈ 0.80
        trades = [(10.0, 0.80)] * 12 + [(-10.0, 0.80)] * 3
        conn = _make_trade_outcomes_conn(trades)
        gap = _compute_calibration_gap(conn)
        assert gap is not None
        assert gap < 0.10, f"Well-calibrated model should have gap < 0.10, got {gap}"

    def test_overconfident_large_gap(self):
        """Predicted edge 0.90 but only 50% win rate → large gap."""
        from learning.drift_detector import _compute_calibration_gap
        trades = [(10.0, 0.90)] * 10 + [(-10.0, 0.90)] * 10
        conn = _make_trade_outcomes_conn(trades)
        gap = _compute_calibration_gap(conn)
        assert gap is not None
        assert gap > 0.30, f"Overconfident model should have gap > 0.30, got {gap}"

    def test_returns_none_with_insufficient_data(self):
        from learning.drift_detector import _compute_calibration_gap
        conn = _make_trade_outcomes_conn([])  # no data
        gap = _compute_calibration_gap(conn)
        assert gap is None

    def test_not_measuring_distance_from_random(self):
        """Metric is NOT |win_rate - 0.5| — must use predicted_edge."""
        from learning.drift_detector import _compute_calibration_gap
        # win_rate = 0.90, avg_fair_value = 0.90 → gap ≈ 0 (well calibrated)
        # Old metric would give |0.90 - 0.5| = 0.40
        trades = [(10.0, 0.90)] * 18 + [(-10.0, 0.90)] * 2
        conn = _make_trade_outcomes_conn(trades)
        gap = _compute_calibration_gap(conn)
        assert gap is not None
        # New metric: |0.90 - 0.90| = 0.0 (calibrated)
        assert gap < 0.15, f"Calibrated model (fv=wr=0.90) should have gap≈0, got {gap}"
