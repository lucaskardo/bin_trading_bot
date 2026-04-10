"""
Session 1: tests for core/provenance.py and the lineage schema in state/db.py.
"""

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from state.db import init_db
from core.provenance import (
    generate_cycle_id,
    generate_signal_uid,
    params_hash,
    create_cycle,
    close_cycle,
    learning_source_filter,
)
from shared.params import Params


# ── helpers ───────────────────────────────────────────────────────────────────

def make_db(tmp_path):
    return init_db(tmp_path / "test.db")


def _cols(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}


# ── ID generation ─────────────────────────────────────────────────────────────

def test_generate_cycle_id_unique():
    a, b = generate_cycle_id(), generate_cycle_id()
    assert a != b
    assert len(a) == 16


def test_generate_signal_uid_unique():
    a, b = generate_signal_uid(), generate_signal_uid()
    assert a != b
    assert len(a) == 12


# ── params_hash ───────────────────────────────────────────────────────────────

def test_params_hash_deterministic():
    p = Params()
    assert params_hash(p) == params_hash(p)


def test_params_hash_differs():
    p1 = Params(base_std_f=4.0)
    p2 = Params(base_std_f=5.0)
    assert params_hash(p1) != params_hash(p2)


# ── create_cycle / close_cycle ─────────────────────────────────────────────────

def test_create_and_close_cycle(tmp_path):
    conn = make_db(tmp_path)
    p = Params()
    cycle_id = create_cycle(conn, "paper", p, cycle_number=1)

    row = conn.execute(
        "SELECT * FROM cycle_ledger WHERE cycle_id=?", (cycle_id,)
    ).fetchone()
    assert row is not None
    assert row["status"] == "open"
    assert row["run_type"] == "paper"
    assert row["cycle_number"] == 1

    close_cycle(conn, cycle_id)
    row = conn.execute(
        "SELECT * FROM cycle_ledger WHERE cycle_id=?", (cycle_id,)
    ).fetchone()
    assert row["status"] == "closed"
    assert row["ended_at"] is not None


def test_close_cycle_failed(tmp_path):
    conn = make_db(tmp_path)
    cycle_id = create_cycle(conn, "test", Params())
    close_cycle(conn, cycle_id, status="failed", error_text="boom")
    row = conn.execute(
        "SELECT * FROM cycle_ledger WHERE cycle_id=?", (cycle_id,)
    ).fetchone()
    assert row["status"] == "failed"
    assert row["error_text"] == "boom"


# ── table existence ───────────────────────────────────────────────────────────

def test_cycle_ledger_exists(tmp_path):
    conn = make_db(tmp_path)
    assert "cycle_ledger" in _tables(conn)


def test_execution_observations_exists(tmp_path):
    conn = make_db(tmp_path)
    assert "execution_observations" in _tables(conn)


# ── column existence ──────────────────────────────────────────────────────────

def test_columns_exist(tmp_path):
    conn = make_db(tmp_path)
    for table in ("predictions", "positions", "orders", "fills", "signal_log", "trade_outcomes"):
        cols = _cols(conn, table)
        assert "cycle_id" in cols, f"{table} missing cycle_id"
        assert "source_env" in cols, f"{table} missing source_env"


def test_signal_uid_on_signal_log_and_predictions(tmp_path):
    conn = make_db(tmp_path)
    assert "signal_uid" in _cols(conn, "signal_log")
    assert "signal_uid" in _cols(conn, "predictions")


def test_forecasts_has_source_env_not_cycle_id(tmp_path):
    conn = make_db(tmp_path)
    cols = _cols(conn, "forecasts")
    assert "source_env" in cols
    assert "cycle_id" not in cols


# ── learning_source_filter ────────────────────────────────────────────────────

def test_learning_source_filter_sql(tmp_path):
    conn = make_db(tmp_path)
    # Insert one row with source_env=NULL and one with 'live'
    conn.execute(
        "INSERT INTO trade_outcomes (timestamp, city, pnl, source_env) VALUES (?,?,?,?)",
        ("2026-01-01T00:00:00+00:00", "NYC", 1.0, None),
    )
    conn.execute(
        "INSERT INTO trade_outcomes (timestamp, city, pnl, source_env) VALUES (?,?,?,?)",
        ("2026-01-01T00:00:00+00:00", "NYC", 2.0, "live"),
    )
    conn.execute(
        "INSERT INTO trade_outcomes (timestamp, city, pnl, source_env) VALUES (?,?,?,?)",
        ("2026-01-01T00:00:00+00:00", "NYC", 3.0, "backtest"),
    )
    conn.commit()

    frag = learning_source_filter()
    rows = conn.execute(
        f"SELECT pnl FROM trade_outcomes WHERE {frag} ORDER BY pnl"
    ).fetchall()
    pnls = [r[0] for r in rows]
    assert pnls == [1.0, 2.0], f"Expected [1.0, 2.0], got {pnls}"


def test_learning_source_filter_with_prefix(tmp_path):
    conn = make_db(tmp_path)
    frag = learning_source_filter("t")
    # Should contain "t.source_env"
    assert "t.source_env" in frag
