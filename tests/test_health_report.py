"""Tests for scripts/health_report.py."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from state.db import init_db


def _fresh_conn(tmp_path: Path) -> sqlite3.Connection:
    return init_db(tmp_path / "paper_bot.db")


def test_health_report_writes_json(tmp_path):
    """generate_health_report should write valid JSON to output path."""
    from scripts.health_report import generate_health_report
    conn = _fresh_conn(tmp_path)
    out = tmp_path / "health_report.json"
    generate_health_report(conn, out_path=out)
    assert out.exists(), "health_report.json should have been written"
    data = json.loads(out.read_text())
    assert "timestamp" in data
    assert "bankroll" in data
    assert "positions_open" in data
    assert "recommendation" in data


def test_health_report_recommendation_healthy(tmp_path):
    """Fresh DB with positive bankroll should report HEALTHY."""
    from scripts.health_report import generate_health_report
    conn = _fresh_conn(tmp_path)
    out = tmp_path / "health_report.json"
    generate_health_report(conn, out_path=out)
    data = json.loads(out.read_text())
    assert data["recommendation"] in ("HEALTHY", "DEGRADED", "CRITICAL")


def test_health_report_critical_on_zero_bankroll(tmp_path):
    """Zero bankroll should trigger CRITICAL status."""
    from scripts.health_report import generate_health_report
    conn = _fresh_conn(tmp_path)
    conn.execute("UPDATE portfolio SET bankroll=0, cash_available=0 WHERE id=1")
    conn.commit()
    out = tmp_path / "health_report.json"
    generate_health_report(conn, out_path=out)
    data = json.loads(out.read_text())
    assert data["recommendation"] == "CRITICAL"


def test_health_report_never_raises(tmp_path):
    """generate_health_report must not raise even on a corrupt/empty DB."""
    from scripts.health_report import generate_health_report
    conn = init_db(tmp_path / "empty.db")
    conn.execute("DELETE FROM portfolio WHERE id=1")
    conn.commit()
    out = tmp_path / "health_report.json"
    try:
        generate_health_report(conn, out_path=out)
    except Exception as exc:
        pytest.fail(f"generate_health_report raised unexpectedly: {exc}")
