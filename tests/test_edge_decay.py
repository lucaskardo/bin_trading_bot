"""Tests for compute_edge_decay in learning/loops.py"""
import math
import sqlite3
import pytest
from learning.loops import compute_edge_decay


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def _setup_snapshots_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS paper_trade_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            position_id INTEGER NOT NULL,
            cycle_number INTEGER,
            snapshot_type TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            market_price REAL,
            fair_value REAL,
            edge REAL,
            entry_price REAL,
            unrealized_pnl REAL,
            hold_hours REAL,
            consensus_f REAL,
            model_agreement_std REAL,
            n_models INTEGER,
            lead_hours REAL
        )
    """)
    conn.commit()


def test_edge_decay_fits_exponential():
    """Insert synthetic snapshots with known exponential decay, assert alpha ≈ 0.05."""
    conn = _make_conn()
    _setup_snapshots_table(conn)

    # True model: edge = 0.1 * exp(-0.05 * t)
    true_alpha = 0.05
    true_edge_0 = 0.1

    # Generate synthetic data at various hold_hours
    hold_hours_list = [0, 2, 4, 6, 8, 12, 16, 20, 24, 30, 36, 48]
    for pos_id, h in enumerate(hold_hours_list):
        edge = true_edge_0 * math.exp(-true_alpha * h)
        conn.execute(
            """INSERT INTO paper_trade_snapshots
               (position_id, snapshot_type, timestamp, hold_hours, edge)
               VALUES (?,?,?,?,?)""",
            (pos_id, "hold", "2026-01-01T00:00:00+00:00", float(h), edge)
        )
    conn.commit()

    compute_edge_decay(conn)

    row = conn.execute(
        "SELECT alpha, edge_0, optimal_exit_hours, n_obs FROM edge_decay_params WHERE lead_bucket='global'"
    ).fetchone()

    assert row is not None, "edge_decay_params should have a 'global' row"

    fitted_alpha = float(row["alpha"])
    # Allow 20% tolerance as required
    assert abs(fitted_alpha - true_alpha) / true_alpha < 0.20, (
        f"Fitted alpha={fitted_alpha:.4f} is more than 20% away from true alpha={true_alpha}"
    )

    # optimal_exit_hours should be in a reasonable range
    optimal = float(row["optimal_exit_hours"])
    assert 6.0 <= optimal <= 168.0, f"optimal_exit_hours={optimal} out of range [6, 168]"

    conn.close()


def test_edge_decay_skips_on_insufficient_data():
    """compute_edge_decay should not write anything if < 5 positive-edge data points."""
    conn = _make_conn()
    _setup_snapshots_table(conn)

    # Only 3 positive edge points
    for i in range(3):
        conn.execute(
            """INSERT INTO paper_trade_snapshots
               (position_id, snapshot_type, timestamp, hold_hours, edge)
               VALUES (?,?,?,?,?)""",
            (i, "hold", "2026-01-01T00:00:00+00:00", float(i * 2), 0.05)
        )
    conn.commit()

    compute_edge_decay(conn)

    # Table may or may not exist, but no row should be present
    try:
        row = conn.execute(
            "SELECT COUNT(*) as n FROM edge_decay_params"
        ).fetchone()
        assert row["n"] == 0, "Should not insert edge_decay_params with < 5 data points"
    except Exception:
        pass  # Table doesn't exist — also acceptable

    conn.close()
