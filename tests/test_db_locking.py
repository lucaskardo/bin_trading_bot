"""Tests for Phase 0: DB locking elimination.

Verifies:
1. run_once() accepts a conn parameter and reuses it (no second init_db() call)
2. rotate_backup() accepts a conn parameter and uses conn.backup() (no extra connect)
3. busy_timeout is 60000 ms
"""

import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from state.db import init_db, rotate_backup, _open_connection


# ---------------------------------------------------------------------------
# Test 1: run_once() uses the conn passed to it, does NOT call init_db() again
# ---------------------------------------------------------------------------

def test_run_once_uses_passed_conn(tmp_path, monkeypatch):
    """When conn is provided to run_once(), it must not call init_db() internally."""
    db_file = tmp_path / "test.db"
    conn = init_db(db_file)

    init_db_call_count = []

    original_init_db = __import__("state.db", fromlist=["init_db"]).init_db

    def counting_init_db(path=None):
        init_db_call_count.append(1)
        return original_init_db(path)

    # Patch all the expensive operations in run_once()
    monkeypatch.setenv("BANKROLL", "1000")

    import main as _main

    with patch.object(_main, "init_db", side_effect=counting_init_db) as mock_init, \
         patch.object(_main, "migrate_from_json"), \
         patch.object(_main, "startup_checks"), \
         patch.object(_main, "rotate_backup"), \
         patch.object(_main, "_fetch_markets", return_value=[]), \
         patch.object(_main, "_fetch_forecasts", return_value=[]), \
         patch.object(_main, "_load_open_positions", return_value=[]), \
         patch.object(_main, "_settle_expired_positions", return_value=({}, [])), \
         patch.object(_main, "_write_cycle_metrics"), \
         patch.object(_main, "_maybe_run_autoresearch"), \
         patch.object(_main, "_acquire_pid_lock"), \
         patch("strategy_router.brain.Brain") as MockBrain:

        mock_brain_instance = MagicMock()
        mock_brain_instance.run_cycle.return_value = {
            "cycle_at": "2026-01-01",
            "signals_generated": 0,
            "signals_executable": 0,
            "signals_shadow": 0,
            "signals_filtered": 0,
            "exits": 0,
            "scores": [],
            "allocations": [],
            "orders": [],
            "executed": 0,
            "dry_run": True,
        }
        MockBrain.return_value = mock_brain_instance

        _main.run_once(paper=True, conn=conn)

    # init_db should NOT have been called since conn was passed
    assert mock_init.call_count == 0, (
        f"init_db was called {mock_init.call_count} time(s) even though conn was passed"
    )


# ---------------------------------------------------------------------------
# Test 2: run_once() calls init_db() when no conn is passed (standalone mode)
# ---------------------------------------------------------------------------

def test_run_once_calls_init_db_when_no_conn(tmp_path, monkeypatch):
    """When conn is NOT provided, run_once() must call init_db() to get a connection."""
    db_file = tmp_path / "test.db"
    conn = init_db(db_file)

    monkeypatch.setenv("BANKROLL", "1000")

    import main as _main

    with patch.object(_main, "init_db", return_value=conn) as mock_init, \
         patch.object(_main, "migrate_from_json"), \
         patch.object(_main, "startup_checks"), \
         patch.object(_main, "rotate_backup"), \
         patch.object(_main, "_fetch_markets", return_value=[]), \
         patch.object(_main, "_fetch_forecasts", return_value=[]), \
         patch.object(_main, "_load_open_positions", return_value=[]), \
         patch.object(_main, "_settle_expired_positions", return_value=({}, [])), \
         patch.object(_main, "_write_cycle_metrics"), \
         patch.object(_main, "_maybe_run_autoresearch"), \
         patch.object(_main, "_acquire_pid_lock"), \
         patch("strategy_router.brain.Brain") as MockBrain:

        mock_brain_instance = MagicMock()
        mock_brain_instance.run_cycle.return_value = {
            "cycle_at": "2026-01-01",
            "signals_generated": 0,
            "signals_executable": 0,
            "signals_shadow": 0,
            "signals_filtered": 0,
            "exits": 0,
            "scores": [],
            "allocations": [],
            "orders": [],
            "executed": 0,
            "dry_run": True,
        }
        MockBrain.return_value = mock_brain_instance

        _main.run_once(paper=True)  # no conn argument

    assert mock_init.call_count >= 1, "init_db should be called when conn is not provided"


# ---------------------------------------------------------------------------
# Test 3: rotate_backup() accepts a conn parameter and uses conn.backup()
# ---------------------------------------------------------------------------

def test_rotate_backup_uses_passed_conn(tmp_path):
    """When conn is passed to rotate_backup(), it must use conn.backup() (no extra connect)."""
    db_file = tmp_path / "test.db"
    conn = init_db(db_file)
    # Write something so backup is meaningful
    conn.execute("INSERT OR REPLACE INTO portfolio (id, bankroll, cash_available) VALUES (1, 500, 500)")
    conn.commit()

    sqlite3_connect_calls = []
    original_connect = sqlite3.connect

    def counting_connect(path, **kwargs):
        sqlite3_connect_calls.append(path)
        return original_connect(path, **kwargs)

    with patch("sqlite3.connect", side_effect=counting_connect):
        backup_path = rotate_backup(db_file, conn=conn, n_keep=5)

    assert backup_path.exists(), "Backup file should have been created"
    # sqlite3.connect should only be called for the destination (backup file), not source
    # (source uses the passed conn)
    source_connects = [p for p in sqlite3_connect_calls if "backup" not in str(p)]
    assert len(source_connects) == 0, (
        f"rotate_backup opened source DB via sqlite3.connect even though conn was passed: {source_connects}"
    )


# ---------------------------------------------------------------------------
# Test 4: busy_timeout is 60000 ms
# ---------------------------------------------------------------------------

def test_busy_timeout_is_60000(tmp_path):
    """_open_connection must set busy_timeout to 60000."""
    db_file = tmp_path / "timeout_test.db"
    conn = _open_connection(db_file)
    result = conn.execute("PRAGMA busy_timeout").fetchone()
    conn.close()
    assert result[0] == 60000, f"busy_timeout should be 60000, got {result[0]}"
