"""Tests for learning/drift_detector.py"""
import sqlite3
import pytest
from learning.drift_detector import detect_drift, _BASELINE_WIN_RATE, _WIN_RATE_STD


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city TEXT,
            status TEXT,
            realized_pnl REAL,
            size_usd REAL,
            closed_at TEXT,
            exit_reason TEXT,
            source_env TEXT
        );
        CREATE TABLE accuracy_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city TEXT,
            model TEXT,
            predicted REAL,
            actual REAL
        );
    """)
    conn.commit()
    return conn


def _insert_trade(conn, status, pnl, exit_reason="settlement"):
    conn.execute(
        "INSERT INTO positions (city, status, realized_pnl, size_usd, closed_at, exit_reason) "
        "VALUES ('NYC', ?, ?, 50.0, datetime('now'), ?)",
        (status, pnl, exit_reason),
    )


def test_drift_alert_on_low_win_rate():
    """
    Historical 200 trades at 94% win rate (establishes baseline), then
    50 recent trades at 50% win rate → alert generated.
    """
    conn = _make_conn()
    # Historical baseline: 188 WON, 12 LOST = 94% win rate (200 trades total)
    for i in range(188):
        _insert_trade(conn, "WON", 5.0)
    for i in range(12):
        _insert_trade(conn, "LOST", -5.0)
    # Recent window (last 50 trades): 50% win rate
    for i in range(25):
        _insert_trade(conn, "WON", 5.0)
    for i in range(25):
        _insert_trade(conn, "LOST", -5.0)
    conn.commit()

    result = detect_drift(conn, output_path=None)
    assert result is not None, "Expected drift alert with 50% win rate vs 94% baseline"
    metrics = [a["metric"] for a in result["alerts"]]
    assert "win_rate" in metrics, f"Expected win_rate alert, got {metrics}"
    win_rate_alert = next(a for a in result["alerts"] if a["metric"] == "win_rate")
    assert win_rate_alert["current"] == pytest.approx(0.5, abs=0.01)
    assert win_rate_alert["deviation_sigma"] > 2.0


def test_no_alert_when_within_baseline():
    """
    50 trades with 94% win rate (matches baseline) → no alert.
    """
    conn = _make_conn()
    for i in range(47):
        _insert_trade(conn, "WON", 5.0)
    for i in range(3):
        _insert_trade(conn, "LOST", -5.0)
    conn.commit()

    result = detect_drift(conn, output_path=None)
    assert result is None, f"Expected no drift alert at 94% win rate, got {result}"


def test_drift_detector_on_insufficient_data_returns_none():
    """
    With fewer than 10 trades, detector returns None (not enough data).
    """
    conn = _make_conn()
    for i in range(5):
        _insert_trade(conn, "WON", 5.0)
    conn.commit()

    result = detect_drift(conn, output_path=None)
    assert result is None, "Insufficient data must return None, not an alert"


def test_drift_alert_written_to_file(tmp_path):
    """
    Alert is written to the output JSONL file.
    """
    import json
    conn = _make_conn()
    for _ in range(50):
        _insert_trade(conn, "LOST", -5.0)  # 0% win rate → definitely drifted
    conn.commit()

    out = tmp_path / "drift_alerts.jsonl"
    result = detect_drift(conn, output_path=out)
    assert result is not None
    assert out.exists()
    lines = out.read_text().strip().split("\n")
    assert len(lines) >= 1
    record = json.loads(lines[0])
    assert "alerts" in record
    assert "current_metrics" in record
    assert "last_20_trades" in record


def test_no_alert_empty_db():
    """Empty positions table → None (no data)."""
    conn = _make_conn()
    result = detect_drift(conn, output_path=None)
    assert result is None
