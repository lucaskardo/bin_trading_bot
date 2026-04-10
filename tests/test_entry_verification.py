"""Phase 5 tests — post-trade entry verification.

Tests verify:
1. verify_recent_entries flags stale entries (current_edge < 50% of entry_edge)
2. Healthy entries (ratio >= 0.5) are not flagged
3. Old positions (> 10 min) are ignored
4. Empty forecasts list returns [] without raising
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

import pytest

from shared.params import Params
from learning.loops import verify_recent_entries


def _make_conn() -> sqlite3.Connection:
    """In-memory DB with positions and entry_verification tables."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS positions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker          TEXT,
            city            TEXT,
            target_date     TEXT,
            market_type     TEXT DEFAULT 'above',
            high_f          REAL,
            low_f           REAL,
            side            TEXT DEFAULT 'NO',
            entry_price     REAL,
            edge_at_entry   REAL,
            status          TEXT DEFAULT 'OPENED',
            opened_at       TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS entry_verification (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            position_id     INTEGER NOT NULL,
            city            TEXT,
            target_date     TEXT,
            edge_at_entry   REAL,
            current_edge    REAL,
            edge_ratio      REAL,
            flag            TEXT,
            verified_at     TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    conn.commit()
    return conn


def _params() -> Params:
    import dataclasses
    return dataclasses.replace(
        Params(),
        use_monte_carlo=False,
        use_empirical_ensemble=False,
        base_std_f=4.0,
    )


def _opened_at(minutes_ago: float) -> str:
    """Return ISO timestamp for N minutes ago."""
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _insert_position(conn, city: str = "NYC", target_date: str = "2026-06-15",
                     side: str = "NO", entry_price: float = 0.70,
                     edge_at_entry: float = 0.15,
                     minutes_ago: float = 2.0) -> int:
    cursor = conn.execute(
        """INSERT INTO positions
           (city, target_date, market_type, high_f, low_f, side, entry_price,
            edge_at_entry, status, opened_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (city, target_date, "above", 75.0, None, side,
         entry_price, edge_at_entry, "OPENED", _opened_at(minutes_ago)),
    )
    conn.commit()
    return cursor.lastrowid


class TestVerifyFlagsStaleEntry:
    """current_edge < 50% of entry_edge → 'stale' flag in entry_verification."""

    def test_stale_entry_creates_db_row(self):
        conn = _make_conn()
        pos_id = _insert_position(conn, edge_at_entry=0.15, entry_price=0.70)

        # Mock compute_fair_value: fv=0.68 → current_edge(NO) = (1-0.68) - (1-0.70) = 0.32 - 0.30 = 0.02
        # ratio = 0.02 / 0.15 ≈ 0.13 < 0.5 → stale
        with patch("core.forecaster.compute_fair_value", return_value=(0.68, 68.0, 4.0, 2)):
            result = verify_recent_entries(conn, [], _params())

        assert len(result) == 1, f"Expected 1 flagged entry, got {len(result)}"
        assert result[0]["position_id"] == pos_id
        row = conn.execute(
            "SELECT * FROM entry_verification WHERE position_id = ?", (pos_id,)
        ).fetchone()
        assert row is not None, "Expected row in entry_verification table"
        assert row["flag"] == "stale"

    def test_edge_ratio_stored_correctly(self):
        conn = _make_conn()
        pos_id = _insert_position(conn, edge_at_entry=0.15, entry_price=0.70)

        # fv=0.68 → current_edge(NO) = 0.32 - 0.30 = 0.02, ratio = 0.02/0.15 ≈ 0.133
        with patch("core.forecaster.compute_fair_value", return_value=(0.68, 68.0, 4.0, 2)):
            verify_recent_entries(conn, [], _params())

        row = conn.execute(
            "SELECT edge_ratio FROM entry_verification WHERE position_id = ?", (pos_id,)
        ).fetchone()
        assert row is not None
        assert row["edge_ratio"] == pytest.approx(0.02 / 0.15, abs=0.01)


class TestVerifyHealthyEntryNoFlag:
    """current_edge >= 50% of entry_edge → no flag, no DB row."""

    def test_healthy_entry_not_flagged(self):
        conn = _make_conn()
        pos_id = _insert_position(conn, edge_at_entry=0.15, entry_price=0.70)

        # fv=0.57 → current_edge(NO) = (1-0.57) - (1-0.70) = 0.43 - 0.30 = 0.13
        # ratio = 0.13/0.15 ≈ 0.87 >= 0.5 → not stale
        with patch("core.forecaster.compute_fair_value", return_value=(0.57, 70.0, 4.0, 2)):
            result = verify_recent_entries(conn, [], _params())

        assert result == [], f"Expected no flagged entries, got {result}"
        count = conn.execute("SELECT COUNT(*) FROM entry_verification").fetchone()[0]
        assert count == 0, "Expected no rows in entry_verification"


class TestVerifyOldPositionIgnored:
    """Positions opened > 10 minutes ago are not checked."""

    def test_old_position_not_checked(self):
        conn = _make_conn()
        _insert_position(conn, edge_at_entry=0.15, minutes_ago=20.0)

        with patch("core.forecaster.compute_fair_value", return_value=(0.68, 68.0, 4.0, 2)) as mock_fv:
            result = verify_recent_entries(conn, [], _params())

        assert result == [], "Old position should not be flagged"
        mock_fv.assert_not_called()


class TestVerifyNoCrashOnEmptyForecasts:
    """Empty forecast list → returns [] without raising."""

    def test_empty_forecasts_returns_empty_list(self):
        conn = _make_conn()
        # No positions at all
        result = verify_recent_entries(conn, [], _params())
        assert result == []

    def test_no_crash_with_recent_position_and_no_forecasts(self):
        conn = _make_conn()
        _insert_position(conn, edge_at_entry=0.15)

        # compute_fair_value returns None (no forecasts match) → position skipped
        with patch("core.forecaster.compute_fair_value", return_value=(None, 0.0, 4.0, 0)):
            result = verify_recent_entries(conn, [], _params())

        assert result == [], "Should return [] when compute_fair_value returns None"
