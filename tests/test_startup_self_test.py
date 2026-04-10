"""Tests for _startup_self_test() in main.py."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from state.db import init_db


def _fresh_conn(tmp_path: Path) -> sqlite3.Connection:
    return init_db(tmp_path / "test.db")


def test_self_test_passes_on_healthy_db(tmp_path):
    """_startup_self_test should pass silently on a fresh DB."""
    from main import _startup_self_test
    conn = _fresh_conn(tmp_path)
    # Should not raise
    _startup_self_test(conn)


def test_self_test_recreates_missing_portfolio(tmp_path):
    """_startup_self_test should auto-repair missing portfolio singleton."""
    from main import _startup_self_test
    conn = _fresh_conn(tmp_path)
    conn.execute("DELETE FROM portfolio WHERE id=1")
    conn.commit()

    row = conn.execute("SELECT id FROM portfolio WHERE id=1").fetchone()
    assert row is None, "portfolio row should be gone before self-test"

    _startup_self_test(conn)

    row = conn.execute("SELECT id FROM portfolio WHERE id=1").fetchone()
    assert row is not None, "_startup_self_test should have recreated portfolio"


def test_self_test_detects_required_tables(tmp_path):
    """_startup_self_test should pass when all required tables exist."""
    from main import _startup_self_test
    conn = _fresh_conn(tmp_path)
    # Should not raise — all tables should exist in a fresh DB
    _startup_self_test(conn)


def test_self_test_never_raises(tmp_path):
    """_startup_self_test must never propagate exceptions (bulkhead pattern)."""
    from main import _startup_self_test
    # Use a fresh DB but close the underlying connection to simulate errors.
    # We just verify it doesn't raise even with a weird state.
    conn = _fresh_conn(tmp_path)
    conn.execute("DELETE FROM portfolio WHERE id=1")
    conn.commit()
    try:
        _startup_self_test(conn)
    except Exception as exc:
        pytest.fail(f"_startup_self_test raised unexpectedly: {exc}")
