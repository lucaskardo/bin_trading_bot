"""Tests for scripts/execution_reconciliation.py."""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from tests.helpers.factories import make_db


def test_script_imports():
    """The reconciliation script must be importable without error."""
    import scripts.execution_reconciliation as er
    assert hasattr(er, "run_reconciliation")


def test_empty_db_handles_gracefully(tmp_path, capsys):
    """Running against an empty DB must not crash."""
    conn = make_db(tmp_path)
    conn.close()
    db_path = str(tmp_path / "test.db")

    from scripts.execution_reconciliation import run_reconciliation
    run_reconciliation(db_path)  # must not raise

    out = capsys.readouterr().out
    assert "No execution observations found" in out or "ERROR" not in out


def test_with_observations(tmp_path, capsys):
    """Report runs and includes summary when observations exist."""
    conn = make_db(tmp_path)
    conn.execute("""
        INSERT INTO execution_observations
            (city, side, intended_price, fill_price, slippage_cents,
             fees_paid, size_usd, depth_at_entry, position_id,
             source_env, recorded_at)
        VALUES ('NYC', 'YES', 0.60, 0.615, 1.5, 0.012, 50.0, 500.0, NULL,
                'paper', '2026-04-01T00:00:00+00:00')
    """)
    conn.commit()
    conn.close()
    db_path = str(tmp_path / "test.db")

    from scripts.execution_reconciliation import run_reconciliation
    run_reconciliation(db_path, last=10)

    out = capsys.readouterr().out
    assert "EXECUTION RECONCILIATION" in out
    assert "SUMMARY" in out
    assert "NYC" in out
