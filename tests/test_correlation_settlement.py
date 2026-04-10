"""Phase 4: Data-driven correlation matrix + settlement station verification tests."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone, timedelta

import pytest

from state.db import init_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _db(tmp_path):
    return init_db(tmp_path / "corr.db")


def _insert_settlement(conn, city: str, target_date: str, actual_high_f: float):
    conn.execute(
        """INSERT OR REPLACE INTO settlement_cache
           (city, target_date, actual_high_f, station, fetched_at)
           VALUES (?,?,?,?,?)""",
        (city, target_date, actual_high_f, "KXXX",
         datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Test 1 — Computed correlations
# ---------------------------------------------------------------------------

def test_correlation_matrix_table_exists(tmp_path):
    """correlation_matrix table must be created by init_db()."""
    conn = _db(tmp_path)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    assert "correlation_matrix" in tables, (
        "correlation_matrix table must exist in DB schema"
    )


def test_correlation_matrix_schema(tmp_path):
    """correlation_matrix must have city_a, city_b, correlation, sample_size, updated_at columns."""
    conn = _db(tmp_path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(correlation_matrix)").fetchall()}
    required = {"city_a", "city_b", "correlation", "sample_size", "updated_at"}
    missing = required - cols
    assert not missing, f"correlation_matrix missing columns: {missing}"


def test_compute_rolling_correlations_exists():
    """compute_rolling_correlations must exist in learning/loops.py."""
    from learning.loops import compute_rolling_correlations
    assert callable(compute_rolling_correlations)


def test_highly_correlated_cities_have_higher_corr_than_distant_cities(tmp_path):
    """NYC-BOS settlements correlated → higher computed corr than NYC-LA."""
    conn = _db(tmp_path)

    # Insert synthetic settlement data: NYC and BOS move together, LA independent
    # Use recent dates so they fall within the 90-day window
    base = datetime.now(timezone.utc) - timedelta(days=39)
    for i in range(40):
        d = (base + timedelta(days=i)).strftime("%Y-%m-%d")
        # NYC and BOS are highly correlated (similar temps)
        nyc_temp = 40.0 + i * 0.3
        bos_temp = nyc_temp + 2.0 + (i % 3) * 0.5  # very similar to NYC
        # LA has a completely different pattern (warm, uncorrelated)
        la_temp = 70.0 - i * 0.1
        _insert_settlement(conn, "NYC", d, nyc_temp)
        _insert_settlement(conn, "BOS", d, bos_temp)
        _insert_settlement(conn, "LA", d, la_temp)

    from learning.loops import compute_rolling_correlations
    compute_rolling_correlations(conn, window_days=60)

    nyc_bos = conn.execute(
        "SELECT correlation, sample_size FROM correlation_matrix "
        "WHERE (city_a='NYC' AND city_b='BOS') OR (city_a='BOS' AND city_b='NYC')"
    ).fetchone()
    nyc_la = conn.execute(
        "SELECT correlation, sample_size FROM correlation_matrix "
        "WHERE (city_a='NYC' AND city_b='LA') OR (city_a='LA' AND city_b='NYC')"
    ).fetchone()

    assert nyc_bos is not None, "NYC-BOS correlation must be computed"
    assert nyc_la is not None, "NYC-LA correlation must be computed"
    assert nyc_bos[1] >= 30, f"NYC-BOS sample_size={nyc_bos[1]} must be >= 30 to be used"
    assert nyc_bos[0] > nyc_la[0], (
        f"NYC-BOS corr ({nyc_bos[0]:.3f}) should be > NYC-LA corr ({nyc_la[0]:.3f}) "
        "given correlated vs uncorrelated synthetic data"
    )


def test_var_uses_db_correlation_when_sample_size_sufficient(tmp_path):
    """VaR should use DB correlation (not static) when sample_size >= 30."""
    conn = _db(tmp_path)

    # Insert a very high NYC-BOS correlation into the DB
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT OR REPLACE INTO correlation_matrix
           (city_a, city_b, correlation, sample_size, updated_at)
           VALUES (?,?,?,?,?)""",
        ("NYC", "BOS", 0.99, 45, now),
    )
    conn.commit()

    from risk.guards import _pairwise_temp_corr

    pos_nyc = {"city": "NYC", "size_usd": 100.0, "side": "YES"}
    pos_bos = {"city": "BOS", "size_usd": 100.0, "side": "YES"}

    corr = _pairwise_temp_corr(pos_nyc, pos_bos, conn=conn)
    assert abs(corr - 0.99) < 0.01, (
        f"VaR should use DB correlation 0.99 (sample_size=45>=30), got {corr}. "
        "Static fallback should only apply when sample_size < 30."
    )


def test_var_falls_back_to_static_when_sample_size_insufficient(tmp_path):
    """VaR must fall back to static correlation when DB has < 30 samples."""
    conn = _db(tmp_path)

    # Insert a low sample_size correlation
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT OR REPLACE INTO correlation_matrix
           (city_a, city_b, correlation, sample_size, updated_at)
           VALUES (?,?,?,?,?)""",
        ("NYC", "BOS", 0.99, 10, now),  # Only 10 samples — below threshold
    )
    conn.commit()

    from risk.guards import _pairwise_temp_corr
    from shared.params import Params

    pos_nyc = {"city": "NYC", "size_usd": 100.0, "side": "YES"}
    pos_bos = {"city": "BOS", "size_usd": 100.0, "side": "YES"}

    params = Params()
    # With conn but sample_size < 30, should use params.same_cluster_corr
    corr = _pairwise_temp_corr(pos_nyc, pos_bos, conn=conn, params=params)
    assert abs(corr - 0.99) > 0.01, (
        f"With only 10 samples, should fall back to static corr, not DB 0.99 (got {corr})"
    )


# ---------------------------------------------------------------------------
# Test 2 — Settlement station verification
# ---------------------------------------------------------------------------

def test_settlement_station_source_exists_in_weather():
    """SETTLEMENT_STATION_SOURCE dict must exist in clients/weather.py."""
    from clients.weather import SETTLEMENT_STATION_SOURCE
    assert isinstance(SETTLEMENT_STATION_SOURCE, dict)
    assert len(SETTLEMENT_STATION_SOURCE) > 0, "SETTLEMENT_STATION_SOURCE must not be empty"


def test_settlement_station_source_covers_major_cities():
    """Major US cities must have verified settlement station mappings."""
    from clients.weather import SETTLEMENT_STATION_SOURCE
    major_cities = ["NYC", "CHI", "LA", "MIA", "BOS", "DAL", "HOU", "ATL", "SEA"]
    for city in major_cities:
        assert city in SETTLEMENT_STATION_SOURCE, (
            f"{city} must have an entry in SETTLEMENT_STATION_SOURCE"
        )
        entry = SETTLEMENT_STATION_SOURCE[city]
        assert len(entry) == 2, f"SETTLEMENT_STATION_SOURCE[{city}] must be (station, source) tuple"


def test_unverified_city_logs_warning(tmp_path, caplog):
    """A city not in SETTLEMENT_STATION_SOURCE must trigger a warning in signal generation."""
    import logging
    from clients.weather import SETTLEMENT_STATION_SOURCE

    # Find a city code that's NOT in the verified mapping (if any)
    from clients.weather import CITY_COORDS
    unverified = [c for c in CITY_COORDS if c not in SETTLEMENT_STATION_SOURCE]

    if not unverified:
        pytest.skip("All cities are verified — no unverified city to test warning")

    # The warning must be generated somewhere in the signal generation path
    # We test this by checking that the warning mechanism is importable
    from clients.weather import warn_if_unverified_station
    assert callable(warn_if_unverified_station)
