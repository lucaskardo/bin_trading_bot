"""
Session 3: Tests for collect_forecast_residuals in learning/loops.py.
"""

import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from state.db import init_db
from learning.loops import collect_forecast_residuals


def make_db(tmp_path):
    return init_db(tmp_path / "test.db")


def _insert_settlement(conn, city, target_date, actual_high_f):
    conn.execute(
        "INSERT OR REPLACE INTO settlement_cache (city, target_date, actual_high_f, station) "
        "VALUES (?,?,?,?)",
        (city, target_date, actual_high_f, "TEST"),
    )
    conn.commit()


def _insert_forecast(conn, city, target_date, model_name, predicted_high_f,
                     run_id=None, publish_time=None, fetched_at=None):
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """INSERT INTO forecasts
           (city, target_date, model_name, predicted_high_f, run_id, publish_time, fetched_at)
           VALUES (?,?,?,?,?,?,?)""",
        (city, target_date, model_name, predicted_high_f,
         run_id, publish_time, fetched_at or now),
    )
    conn.commit()
    return cur.lastrowid


# ── basic collection ──────────────────────────────────────────────────────────

def test_collect_basic(tmp_path):
    conn = make_db(tmp_path)
    city, td = "NYC", "2026-01-15"
    _insert_settlement(conn, city, td, 72.0)
    for model in ("GFS", "ECMWF", "NAM"):
        _insert_forecast(conn, city, td, model, 75.0)

    collect_forecast_residuals(conn)

    count = conn.execute("SELECT COUNT(*) FROM forecast_residuals").fetchone()[0]
    assert count == 3


def test_no_duplicates(tmp_path):
    conn = make_db(tmp_path)
    city, td = "NYC", "2026-01-15"
    _insert_settlement(conn, city, td, 72.0)
    for model in ("GFS", "ECMWF", "NAM"):
        _insert_forecast(conn, city, td, model, 75.0)

    collect_forecast_residuals(conn)
    collect_forecast_residuals(conn)  # second call

    count = conn.execute("SELECT COUNT(*) FROM forecast_residuals").fetchone()[0]
    assert count == 3, f"Expected 3 rows, got {count}"


def test_settlement_limited_not_forecast_rows(tmp_path):
    """LIMIT 200 applies to distinct settlements, not forecast rows."""
    conn = make_db(tmp_path)
    # Insert 300 settlements, each with 5 forecasts
    for i in range(300):
        td = f"2026-01-{(i % 28) + 1:02d}"
        city = f"CITY{i}"
        _insert_settlement(conn, city, td, 70.0)
        for j in range(5):
            _insert_forecast(conn, city, td, f"MODEL{j}", 73.0)

    collect_forecast_residuals(conn)

    count = conn.execute("SELECT COUNT(*) FROM forecast_residuals").fetchone()[0]
    # LIMIT 200 settlements × 5 forecasts = 1000 rows max
    assert count == 1000, f"Expected 1000 rows (200 settlements × 5), got {count}"


def test_consensus_from_all_forecasts(tmp_path):
    conn = make_db(tmp_path)
    city, td = "NYC", "2026-03-10"
    _insert_settlement(conn, city, td, 70.0)
    temps = [71.0, 73.0, 75.0, 77.0, 79.0]
    for i, t in enumerate(temps):
        _insert_forecast(conn, city, td, f"M{i}", t)

    collect_forecast_residuals(conn)

    rows = conn.execute(
        "SELECT consensus_f FROM forecast_residuals WHERE city=? AND target_date=?",
        (city, td),
    ).fetchall()
    assert len(rows) == 5
    expected = sum(temps) / len(temps)
    for r in rows:
        assert abs(r[0] - expected) < 0.01, f"consensus_f={r[0]}, expected {expected}"


def test_lead_from_publish_time(tmp_path):
    conn = make_db(tmp_path)
    city, td = "NYC", "2026-06-15"
    actual = 80.0
    _insert_settlement(conn, city, td, actual)
    # publish_time 10h before midnight EOD of target_date → short
    pub = f"{td}T14:00:00+00:00"  # 10h before midnight → lead=10h → short
    _insert_forecast(conn, city, td, "GFS", 83.0, publish_time=pub)

    collect_forecast_residuals(conn)

    row = conn.execute(
        "SELECT lead_bucket FROM forecast_residuals WHERE city=?", (city,)
    ).fetchone()
    assert row is not None
    assert row[0] == "short"


def test_lead_from_run_id(tmp_path):
    conn = make_db(tmp_path)
    city, td = "NYC", "2026-04-10"
    actual = 68.0
    _insert_settlement(conn, city, td, actual)
    # run_id = 2026040906 → 2026-04-09 06:00Z, target 2026-04-10 → ~18h lead → medium
    _insert_forecast(conn, city, td, "GFS", 71.0, run_id="2026040906")

    collect_forecast_residuals(conn)

    row = conn.execute(
        "SELECT lead_bucket FROM forecast_residuals WHERE city=?", (city,)
    ).fetchone()
    assert row is not None
    assert row[0] == "medium"


def test_season_correct(tmp_path):
    conn = make_db(tmp_path)
    # January → DJF
    _insert_settlement(conn, "NYC", "2026-01-10", 35.0)
    _insert_forecast(conn, "NYC", "2026-01-10", "GFS", 37.0)
    # July → JJA
    _insert_settlement(conn, "NYC", "2026-07-10", 88.0)
    _insert_forecast(conn, "NYC", "2026-07-10", "GFS", 90.0)

    collect_forecast_residuals(conn)

    rows = conn.execute(
        "SELECT target_date, season FROM forecast_residuals WHERE city='NYC' ORDER BY target_date"
    ).fetchall()
    assert len(rows) == 2
    assert rows[0][1] == "DJF"   # January
    assert rows[1][1] == "JJA"   # July


def test_empty_db(tmp_path):
    conn = make_db(tmp_path)
    collect_forecast_residuals(conn)  # must not raise
    count = conn.execute("SELECT COUNT(*) FROM forecast_residuals").fetchone()[0]
    assert count == 0
