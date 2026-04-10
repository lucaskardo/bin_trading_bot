"""Tests for learning/knowledge_store.py"""
import sqlite3
import pytest
from learning.knowledge_store import KnowledgeStore


def _make_conn():
    """Create an in-memory SQLite connection with Row factory."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def test_knowledge_store_on_empty_db():
    """All KnowledgeStore methods return sensible defaults on empty DB."""
    conn = _make_conn()
    ks = KnowledgeStore(conn)

    # city_forecast_accuracy — no accuracy_stats table → returns {}
    acc = ks.city_forecast_accuracy("Chicago")
    assert isinstance(acc, dict)
    assert acc == {}

    # city_win_rate — no positions table → returns 0.5
    wr = ks.city_win_rate("Chicago")
    assert wr == 0.5

    # model_exclusions — no data → returns empty set
    excl = ks.model_exclusions("Chicago")
    assert excl == set()

    # optimal_kelly — win_rate defaults to 0.5, kelly = 2*0.5-1 = 0.0
    kelly = ks.optimal_kelly("Chicago")
    assert kelly == 0.0

    # correlation — no city_correlations table → returns 0.2
    corr = ks.correlation("Chicago", "NYC")
    assert corr == 0.2

    # correlation with same city → 1.0
    corr_same = ks.correlation("Chicago", "Chicago")
    assert corr_same == 1.0

    # edge_decay_rate — no table → returns 0.0
    alpha = ks.edge_decay_rate("global")
    assert alpha == 0.0

    conn.close()


def test_knowledge_store_city_accuracy_with_data():
    """city_forecast_accuracy returns correct mae/bias from accuracy_stats table."""
    conn = _make_conn()

    # accuracy_stats real schema: (city, model_name, mae, n, computed_at)
    conn.execute("""
        CREATE TABLE accuracy_stats (
            city TEXT, model_name TEXT, mae REAL, n INTEGER, computed_at TEXT
        )
    """)
    conn.execute("INSERT INTO accuracy_stats VALUES ('Chicago', 'gfs', 2.0, 2, '2026-01-01')")
    conn.execute("INSERT INTO accuracy_stats VALUES ('Chicago', 'ecmwf', 1.0, 2, '2026-01-01')")
    conn.commit()

    ks = KnowledgeStore(conn)
    acc = ks.city_forecast_accuracy("Chicago")

    assert "gfs" in acc
    assert "ecmwf" in acc
    assert abs(acc["gfs"]["mae"] - 2.0) < 0.01
    assert acc["gfs"]["n_obs"] == 2

    # ecmwf: mae = 1.0
    assert abs(acc["ecmwf"]["mae"] - 1.0) < 0.01

    conn.close()


def test_knowledge_store_correlation():
    """correlation() returns correct value from city_correlations table."""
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
        "INSERT INTO city_correlations VALUES ('Chicago', 'NYC', 0.75, 30, '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()

    ks = KnowledgeStore(conn)

    # Sorted key lookup: ('Chicago','NYC') == sorted(['NYC','Chicago'])
    corr = ks.correlation("Chicago", "NYC")
    assert abs(corr - 0.75) < 0.001

    # Reversed order should also work (key is sorted)
    corr2 = ks.correlation("NYC", "Chicago")
    assert abs(corr2 - 0.75) < 0.001

    # Unknown city pair → default 0.2
    corr3 = ks.correlation("Chicago", "Miami")
    assert corr3 == 0.2

    conn.close()
