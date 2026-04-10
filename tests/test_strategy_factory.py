"""Tests for learning/strategy_factory.py"""
import sqlite3
import pytest
from learning.strategy_factory import discover_patterns, _compute_baseline_win_rate, _bucketize


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE positions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            city              TEXT,
            market_type       TEXT,
            side              TEXT,
            lead_hours_at_entry REAL,
            edge_at_entry     REAL,
            n_models_agreeing INTEGER,
            model_spread_f    REAL,
            distance_to_threshold_f REAL,
            opened_at         TEXT DEFAULT '2026-01-15T12:00:00',
            strategy_name     TEXT,
            source_env        TEXT,
            status            TEXT
        );
        CREATE TABLE sidecar_stages (
            name               TEXT PRIMARY KEY,
            stage              TEXT NOT NULL DEFAULT 'SHADOW',
            quarantine_start_at TEXT
        );
    """)
    conn.commit()
    return conn


def _insert_trade(conn, city, side, edge, spread, status, lead_hours=20.0, n=1):
    conn.execute(
        """INSERT INTO positions
           (city, market_type, side, lead_hours_at_entry, edge_at_entry,
            n_models_agreeing, model_spread_f, distance_to_threshold_f, status)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (city, "HIGH", side, lead_hours, edge, n, spread, 3.0, status),
    )


def test_pattern_scan_finds_known_strong_signal():
    """
    Create 25 WON trades with spread>6°F and edge>10%, plus 5 LOST trades elsewhere.
    The factory should discover the (spread_bucket='>6F', edge_bucket='10-20%') pattern.
    """
    conn = _make_conn()
    # 25 wins with high spread + high edge
    for _ in range(25):
        _insert_trade(conn, "NYC", "YES", edge=0.15, spread=7.0, status="WON")
    # 5 losses with different features (won't pollute the discovered pattern)
    for _ in range(5):
        _insert_trade(conn, "MIA", "NO", edge=0.03, spread=1.0, status="LOST")
    conn.commit()

    patterns = discover_patterns(conn, output_path=None)
    assert len(patterns) > 0
    # At least one pattern should contain the high-spread bucket
    feature_values = set()
    for p in patterns:
        feature_values.update(p["features"].values())
    assert ">6F" in feature_values, f"Expected '>6F' in discovered features, got {feature_values}"


def test_pattern_requires_min_20_trades():
    """
    Patterns with fewer than 20 trades must not be reported, even if win rate is 100%.
    """
    conn = _make_conn()
    # Only 15 wins with same features
    for _ in range(15):
        _insert_trade(conn, "BOS", "YES", edge=0.20, spread=7.0, status="WON")
    # 5 losses as noise
    for _ in range(5):
        _insert_trade(conn, "MIA", "NO", edge=0.03, spread=1.0, status="LOST")
    conn.commit()

    patterns = discover_patterns(conn, output_path=None)
    # No pattern should include BOS (only 15 trades — below min 20)
    for p in patterns:
        assert "BOS" not in p["features"].values(), (
            f"BOS appeared in pattern with only 15 trades: {p}"
        )


def test_pattern_empty_db_returns_empty():
    """No trades → no patterns, no crash."""
    conn = _make_conn()
    patterns = discover_patterns(conn, output_path=None)
    assert patterns == []


def test_pattern_below_win_rate_threshold_not_reported():
    """Pattern with 80% win rate (below 85% threshold) must not be reported."""
    conn = _make_conn()
    # 24 wins + 6 losses = 80% win rate, 30 total (≥20)
    for _ in range(24):
        _insert_trade(conn, "CHI", "YES", edge=0.12, spread=7.0, status="WON")
    for _ in range(6):
        _insert_trade(conn, "CHI", "YES", edge=0.12, spread=7.0, status="LOST")
    conn.commit()

    patterns = discover_patterns(conn, output_path=None)
    # Any pattern including CHI+YES+>6F+10-20% should not appear (win rate 80% < 85%)
    for p in patterns:
        fv = set(p["features"].values())
        if "CHI" in fv and "YES" in fv:
            pytest.fail(f"Pattern with 80% win rate should not be reported: {p}")
