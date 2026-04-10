"""Tests for compute_correlation_matrix in learning/loops.py"""
import sqlite3
import pytest
from learning.loops import compute_correlation_matrix
from learning.knowledge_store import KnowledgeStore


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def _setup_settlement_cache(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settlement_cache (
            city TEXT NOT NULL,
            target_date TEXT NOT NULL,
            actual_high_f REAL NOT NULL,
            station TEXT NOT NULL DEFAULT 'TEST',
            source_url TEXT,
            fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (city, target_date)
        )
    """)
    conn.commit()


def test_correlation_matrix_from_settlements():
    """Insert settlement_cache rows for 2 cities, run compute_correlation_matrix,
    assert city_correlations has a row with plausible correlation value."""
    conn = _make_conn()
    _setup_settlement_cache(conn)

    # Insert 15 matching dates for Chicago and NYC with known correlated temps
    # Chicago temps: 60 + i, NYC temps: 55 + i — perfect positive correlation
    for i in range(15):
        date = f"2026-01-{i+1:02d}"
        chicago_temp = 60.0 + i
        nyc_temp = 55.0 + i  # perfectly correlated, just offset
        conn.execute(
            "INSERT INTO settlement_cache (city, target_date, actual_high_f) VALUES (?,?,?)",
            ("Chicago", date, chicago_temp)
        )
        conn.execute(
            "INSERT INTO settlement_cache (city, target_date, actual_high_f) VALUES (?,?,?)",
            ("NYC", date, nyc_temp)
        )
    conn.commit()

    compute_correlation_matrix(conn)

    # Verify city_correlations table was populated
    row = conn.execute(
        "SELECT * FROM city_correlations WHERE city_a='Chicago' AND city_b='NYC'"
    ).fetchone()
    assert row is not None, "city_correlations should have a row for Chicago-NYC"
    corr = float(row["correlation"])
    # Perfect linear correlation → should be very close to 1.0
    assert corr > 0.99, f"Expected correlation ~1.0, got {corr}"
    assert row["n_obs"] == 15


def test_correlation_matrix_skips_insufficient_pairs():
    """Pairs with fewer than 10 shared dates should be skipped."""
    conn = _make_conn()
    _setup_settlement_cache(conn)

    # Only 5 shared dates — below the 10-date minimum
    for i in range(5):
        date = f"2026-01-{i+1:02d}"
        conn.execute(
            "INSERT INTO settlement_cache (city, target_date, actual_high_f) VALUES (?,?,?)",
            ("Chicago", date, 60.0 + i)
        )
        conn.execute(
            "INSERT INTO settlement_cache (city, target_date, actual_high_f) VALUES (?,?,?)",
            ("NYC", date, 55.0 + i)
        )
    conn.commit()

    compute_correlation_matrix(conn)

    # Should not insert any row
    row = conn.execute("SELECT COUNT(*) as n FROM city_correlations").fetchone()
    assert row["n"] == 0, "Should not insert correlations for pairs with < 10 shared dates"


def test_correlation_used_in_var_calculation():
    """KnowledgeStore.correlation returns expected value from city_correlations table."""
    conn = _make_conn()

    conn.execute("""
        CREATE TABLE city_correlations (
            city_a TEXT NOT NULL,
            city_b TEXT NOT NULL,
            correlation REAL NOT NULL,
            n_obs INTEGER NOT NULL,
            computed_at TEXT NOT NULL,
            PRIMARY KEY (city_a, city_b)
        )
    """)
    conn.execute(
        "INSERT INTO city_correlations VALUES ('Atlanta', 'Dallas', 0.82, 20, '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()

    ks = KnowledgeStore(conn)
    corr = ks.correlation("Atlanta", "Dallas")
    assert abs(corr - 0.82) < 0.001, f"Expected 0.82, got {corr}"

    # Also test reversed order
    corr2 = ks.correlation("Dallas", "Atlanta")
    assert abs(corr2 - 0.82) < 0.001

    conn.close()
