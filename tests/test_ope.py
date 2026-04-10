"""
Session 7: Tests for research/ope.py — DirectMethodEvaluator.
"""

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from state.db import init_db
from research.ope import DirectMethodEvaluator


def make_db(tmp_path):
    return init_db(tmp_path / "test.db")


def _insert_positions(conn, n, edge_fn, lead_fn, pnl_fn):
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("PRAGMA foreign_keys = OFF")
    for i in range(n):
        edge = edge_fn(i)
        lead = lead_fn(i)
        pnl = pnl_fn(i)
        conn.execute(
            """INSERT INTO positions
               (city, ticker, target_date, market_id, side, size_usd, entry_price,
                status, realized_pnl, edge_at_entry, lead_hours_at_entry,
                closed_at, strategy_name)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("NYC", f"MKT-{i}", "2026-06-01", f"MKT-{i}", "YES", 10.0, 0.5,
             "WON" if pnl > 0 else "LOST", pnl, edge, lead, now, "value_entry"),
        )
    conn.commit()


# ── fit ───────────────────────────────────────────────────────────────────────

def test_fit_insufficient_data(tmp_path):
    conn = make_db(tmp_path)
    ope = DirectMethodEvaluator()
    result = ope.fit(conn, min_trades=50)
    assert result is False
    assert not ope._fitted


def test_fit_enough_data(tmp_path):
    conn = make_db(tmp_path)
    _insert_positions(conn, 60, lambda i: 0.1 + i * 0.001, lambda i: 24.0, lambda i: 0.5)
    ope = DirectMethodEvaluator()
    result = ope.fit(conn, min_trades=50)
    assert result is True
    assert ope._fitted
    assert len(ope._trades) == 60


def test_fit_never_raises(tmp_path):
    """fit() on a connection with no positions table should return False, not crash."""
    import sqlite3
    conn = sqlite3.connect(":memory:")
    ope = DirectMethodEvaluator()
    result = ope.fit(conn)
    assert result is False


# ── predict ───────────────────────────────────────────────────────────────────

def test_predict_unfitted_returns_none():
    ope = DirectMethodEvaluator()
    result = ope.predict("NYC", 0.15, 24.0)
    assert result is None


def test_predict_returns_float(tmp_path):
    conn = make_db(tmp_path)
    _insert_positions(conn, 60, lambda i: 0.1 + i * 0.001, lambda i: 24.0, lambda i: 1.0)
    ope = DirectMethodEvaluator()
    ope.fit(conn, min_trades=50)
    result = ope.predict("NYC", 0.15, 24.0)
    assert isinstance(result, float)


# ── veto_promotion ────────────────────────────────────────────────────────────

def test_veto_unfitted_no_veto():
    ope = DirectMethodEvaluator()
    result = ope.veto_promotion(None, "min_executable_edge", 0.10, 0.09)
    assert result is False


def test_veto_non_threshold_param_no_veto(tmp_path):
    conn = make_db(tmp_path)
    _insert_positions(conn, 60, lambda i: 0.1 + i * 0.001, lambda i: 24.0, lambda i: 1.0)
    ope = DirectMethodEvaluator()
    ope.fit(conn, min_trades=50)
    # max_kelly_fraction is not a threshold param → no veto
    result = ope.veto_promotion(conn, "max_kelly_fraction", 0.15, 0.165)
    assert result is False


def test_veto_allows_good_widening(tmp_path):
    """When marginal trades are profitable, widening threshold should not be vetoed."""
    conn = make_db(tmp_path)
    # All trades have high PnL — marginal zone trades also profitable
    _insert_positions(conn, 80, lambda i: 0.05 + i * 0.005, lambda i: 24.0, lambda i: 2.0)
    ope = DirectMethodEvaluator()
    ope.fit(conn, min_trades=50)
    # Widen min_executable_edge from 0.20 → 0.18 (candidate < current → widening)
    result = ope.veto_promotion(conn, "min_executable_edge", 0.20, 0.18)
    # With all-profitable trades, should not veto
    assert result is False


def test_veto_blocks_bad_widening(tmp_path):
    """When marginal trades are loss-making, widening threshold should be vetoed."""
    conn = make_db(tmp_path)
    # Trades above 0.15 are profitable, trades in [0.10, 0.15) are losing
    def pnl_fn(i):
        edge = 0.10 + i * 0.005
        return 1.0 if edge >= 0.15 else -5.0  # large losses in marginal zone

    _insert_positions(
        conn, 80,
        lambda i: 0.10 + i * 0.005,
        lambda i: 24.0,
        pnl_fn,
    )
    ope = DirectMethodEvaluator()
    ope.fit(conn, min_trades=50)
    # Widen from 0.15 to 0.10 — would include the losing marginal trades
    result = ope.veto_promotion(conn, "min_executable_edge", 0.15, 0.10)
    assert result is True


def test_veto_never_raises(tmp_path):
    """veto_promotion must not raise even with bad inputs."""
    conn = make_db(tmp_path)
    _insert_positions(conn, 60, lambda i: 0.1 + i * 0.001, lambda i: 24.0, lambda i: 0.5)
    ope = DirectMethodEvaluator()
    ope.fit(conn, min_trades=50)
    # Should not raise regardless of inputs
    for key in ("min_executable_edge", "near_settlement_edge", "bracket_distance_min_f",
                 "max_kelly_fraction", "nonexistent_param"):
        result = ope.veto_promotion(conn, key, 0.10, 0.09)
        assert isinstance(result, bool)


# ── evolve_params integration ─────────────────────────────────────────────────

def test_evolve_params_ope_veto_blocks(tmp_path):
    """When OPE veto fires, the promotion should not be written to param_versions."""
    from unittest.mock import patch
    from learning.loops import evolve_params
    from shared.params import Params

    conn = make_db(tmp_path)
    params = Params()
    _insert_positions(conn, 60, lambda i: 0.10 + i * 0.001, lambda i: 24.0, lambda i: 0.5)

    # Patch OPE to always veto
    with patch("research.ope.DirectMethodEvaluator") as MockOPE:
        mock_instance = MockOPE.return_value
        mock_instance.fit.return_value = True
        mock_instance.veto_promotion.return_value = True

        with patch("learning.loops._simulate_param_pnl", return_value=1.0):
            with patch("learning.loops._bootstrap_significant", return_value=True):
                result = evolve_params(conn, params, min_settlements=50)

    # OPE vetoed all promotions — param_versions should be empty
    rows = conn.execute("SELECT COUNT(*) FROM param_versions").fetchone()[0]
    assert rows == 0


def test_evolve_params_ope_insufficient_data_no_veto(tmp_path):
    """If OPE has insufficient data (fit=False), evolve_params proceeds normally."""
    from learning.loops import evolve_params
    from shared.params import Params

    conn = make_db(tmp_path)
    params = Params()
    # Insert 60 positions so evolve_params min_settlements is met,
    # but OPE's fit() sees them too (fit will succeed here — we just verify no crash)
    _insert_positions(conn, 60, lambda i: 0.10 + i * 0.001, lambda i: 24.0, lambda i: 0.5)

    # Patch OPE.fit to return False (insufficient data) — should not veto
    with patch("research.ope.DirectMethodEvaluator") as MockOPE:
        mock_instance = MockOPE.return_value
        mock_instance.fit.return_value = False   # insufficient data
        mock_instance.veto_promotion.return_value = True  # would veto if called

        result = evolve_params(conn, params, min_settlements=50)

    # veto_promotion should NOT have been called (fit returned False)
    mock_instance.veto_promotion.assert_not_called()
    assert result is not None
