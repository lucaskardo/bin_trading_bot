"""
TDD tests for Phase 0: populate trade_outcomes with fair_value, edge,
actual_temp, forecast_error from positions table.

Test 1: After _execute_order(), positions row has fair_value_at_entry NOT NULL
Test 2: After _execute_order(), positions row has edge_at_entry NOT NULL
Test 3: After _process_exit() for WON with settlement data, actual_temperature NOT NULL
Test 4: forecast_error = abs(consensus_f_at_entry - actual_temperature) and NOT NULL
Test 5: Existing positions without new columns still work (migration safety)
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from unittest.mock import patch

import pytest

from execution.exchange_executor import PaperExecutor
from shared.params import Params
from state.db import init_db
from strategies.base import Signal
from strategy_router.brain import Brain
from execution.lifecycle import LifecycleAction, PositionStatus


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _db(tmp_path):
    return init_db(tmp_path / "test_outcomes.db")


def _params(**kw) -> Params:
    p = Params()
    p.base_std_f = 4.0
    p.temp_scaling_T = 1.0
    p.use_empirical_ensemble = False
    p.use_monte_carlo = False
    p.min_executable_edge = 0.05
    p.min_depth_usd = 0.0
    p.min_open_interest = 0
    p.bracket_distance_min_f = 0.0
    p.skip_same_day_markets = False
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def _signal(city="NYC", target_date=None, fair_value=0.70, executable_edge=0.18,
            consensus_f=78.5, **kw) -> Signal:
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    return Signal(
        strategy_name="value_entry",
        market_id="mkt1",
        ticker="KXHIGH-NYC-75",
        source="kalshi",
        city=city,
        target_date=target_date,
        market_type="above",
        high_f=75.0,
        market_price=0.30,
        fair_value=fair_value,
        executable_price=0.32,
        edge=0.20,
        executable_edge=executable_edge,
        effective_prob=0.70,
        effective_price=0.32,
        effective_edge=executable_edge,
        confidence=0.8,
        consensus_f=consensus_f,
        agreement=2.0,
        n_models=3,
        side="YES",
        execution_depth_usd=200.0,
        **kw,
    )


def _insert_market(conn, market_id="mkt1", ticker="KXHIGH-NYC-75",
                   city="NYC", target_date=None):
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    conn.execute(
        "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
        "VALUES (?,?,?,?,?,?)",
        (market_id, ticker, city, target_date, "above", "kalshi"),
    )
    conn.commit()


def _execute_order_for_signal(conn, sig: Signal, size_usd=50.0) -> int:
    """Run _execute_order and return the new position id. Patches random to ensure fill."""
    brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
    order = {"signal": sig, "size_usd": size_usd}
    # Patch random.random so PaperExecutor always fills (avoids flaky 10% no-fill)
    with patch("random.random", return_value=0.5):
        brain._execute_order(order)
    conn.commit()
    row = conn.execute(
        "SELECT id FROM positions WHERE ticker=? ORDER BY id DESC LIMIT 1",
        (sig.ticker,),
    ).fetchone()
    return row["id"] if row else None


# ─────────────────────────────────────────────────────────────────────────────
# Test 1 & 2: positions table stores fair_value_at_entry and edge_at_entry
# ─────────────────────────────────────────────────────────────────────────────

class TestPositionsStoreEntryMetadata:
    def test_fair_value_at_entry_not_null(self, tmp_path):
        conn = _db(tmp_path)
        _insert_market(conn)
        sig = _signal(fair_value=0.72)
        pos_id = _execute_order_for_signal(conn, sig)
        assert pos_id is not None
        row = conn.execute(
            "SELECT fair_value_at_entry FROM positions WHERE id=?", (pos_id,)
        ).fetchone()
        assert row is not None
        assert row["fair_value_at_entry"] is not None, "fair_value_at_entry should not be NULL"
        assert abs(row["fair_value_at_entry"] - 0.72) < 1e-6

    def test_edge_at_entry_not_null(self, tmp_path):
        conn = _db(tmp_path)
        _insert_market(conn)
        sig = _signal(executable_edge=0.15)
        pos_id = _execute_order_for_signal(conn, sig)
        assert pos_id is not None
        row = conn.execute(
            "SELECT edge_at_entry FROM positions WHERE id=?", (pos_id,)
        ).fetchone()
        assert row is not None
        assert row["edge_at_entry"] is not None, "edge_at_entry should not be NULL"
        assert abs(row["edge_at_entry"] - 0.15) < 1e-6

    def test_consensus_f_at_entry_not_null(self, tmp_path):
        conn = _db(tmp_path)
        _insert_market(conn)
        sig = _signal(consensus_f=82.3)
        pos_id = _execute_order_for_signal(conn, sig)
        assert pos_id is not None
        row = conn.execute(
            "SELECT consensus_f_at_entry FROM positions WHERE id=?", (pos_id,)
        ).fetchone()
        assert row is not None
        assert row["consensus_f_at_entry"] is not None, "consensus_f_at_entry should not be NULL"
        assert abs(row["consensus_f_at_entry"] - 82.3) < 1e-6


# ─────────────────────────────────────────────────────────────────────────────
# Test 3 & 4: _process_exit populates actual_temperature and forecast_error
# ─────────────────────────────────────────────────────────────────────────────

class TestProcessExitPopulatesOutcome:
    def _setup_won_position(self, conn, city="NYC", consensus_f=78.5, actual_high_f=80.0):
        """Insert a position and settlement cache entry, return position dict."""
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
        _insert_market(conn)

        # Insert the position with new metadata columns
        sig = _signal(city=city, target_date=target_date, consensus_f=consensus_f)
        pos_id = _execute_order_for_signal(conn, sig)

        # Seed settlement_cache with actual temperature
        conn.execute(
            "INSERT OR REPLACE INTO settlement_cache (city, target_date, actual_high_f, station, fetched_at) "
            "VALUES (?,?,?,?,?)",
            (city, target_date, actual_high_f, "KJFK", datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        return pos_id, target_date

    def test_actual_temperature_populated_on_won(self, tmp_path):
        conn = _db(tmp_path)
        pos_id, target_date = self._setup_won_position(conn, actual_high_f=80.0)

        pos_row = dict(conn.execute(
            "SELECT * FROM positions WHERE id=?", (pos_id,)
        ).fetchone())
        # Simulate the WON exit action
        now = datetime.now(timezone.utc).isoformat()
        action = LifecycleAction(
            position_id=pos_id,
            current_status=PositionStatus.OPENED,
            next_status=PositionStatus.WON,
            reason="settlement",
            should_execute=False,
            exit_price=1.0,
            updated_at=now,
        )
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        brain._process_exit(action, [pos_row])
        conn.commit()

        row = conn.execute(
            "SELECT actual_temperature FROM trade_outcomes ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        assert row["actual_temperature"] is not None, "actual_temperature should not be NULL"
        assert abs(row["actual_temperature"] - 80.0) < 1e-6

    def test_forecast_error_computed_on_won(self, tmp_path):
        conn = _db(tmp_path)
        # consensus_f=78.5, actual=80.0 → forecast_error = 1.5
        pos_id, target_date = self._setup_won_position(
            conn, consensus_f=78.5, actual_high_f=80.0
        )
        pos_row = dict(conn.execute(
            "SELECT * FROM positions WHERE id=?", (pos_id,)
        ).fetchone())
        now = datetime.now(timezone.utc).isoformat()
        action = LifecycleAction(
            position_id=pos_id,
            current_status=PositionStatus.OPENED,
            next_status=PositionStatus.WON,
            reason="settlement",
            should_execute=False,
            exit_price=1.0,
            updated_at=now,
        )
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        brain._process_exit(action, [pos_row])
        conn.commit()

        row = conn.execute(
            "SELECT forecast_error, actual_temperature FROM trade_outcomes ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        assert row["forecast_error"] is not None, "forecast_error should not be NULL"
        assert abs(row["forecast_error"] - 1.5) < 1e-6

    def test_fair_value_propagated_to_trade_outcomes(self, tmp_path):
        conn = _db(tmp_path)
        pos_id, _ = self._setup_won_position(conn)
        pos_row = dict(conn.execute(
            "SELECT * FROM positions WHERE id=?", (pos_id,)
        ).fetchone())
        now = datetime.now(timezone.utc).isoformat()
        action = LifecycleAction(
            position_id=pos_id,
            current_status=PositionStatus.OPENED,
            next_status=PositionStatus.WON,
            reason="settlement",
            should_execute=False,
            exit_price=1.0,
            updated_at=now,
        )
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        brain._process_exit(action, [pos_row])
        conn.commit()

        row = conn.execute(
            "SELECT fair_value_at_entry, edge_at_entry FROM trade_outcomes ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        assert row["fair_value_at_entry"] is not None, "fair_value_at_entry in trade_outcomes should not be NULL"
        assert row["edge_at_entry"] is not None, "edge_at_entry in trade_outcomes should not be NULL"


# ─────────────────────────────────────────────────────────────────────────────
# Test 5: Migration safety — old positions (no new columns) still work
# ─────────────────────────────────────────────────────────────────────────────

class TestMigrationSafety:
    def test_old_position_without_new_columns_exits_cleanly(self, tmp_path):
        """A position inserted the old way (no fair_value_at_entry) exits without error."""
        conn = _db(tmp_path)
        now = datetime.now(timezone.utc).isoformat()
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")

        # Insert old-style position (no new columns — they'll be NULL)
        cur = conn.execute(
            "INSERT INTO positions (ticker, city, target_date, market_type, side, "
            "entry_price, size_usd, status, strategy_name, opened_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("KXHIGH-NYC-75", "NYC", target_date, "above", "YES",
             0.40, 50.0, "OPENED", "value_entry", now),
        )
        conn.commit()
        pos_id = cur.lastrowid

        pos_row = dict(conn.execute(
            "SELECT * FROM positions WHERE id=?", (pos_id,)
        ).fetchone())

        now2 = datetime.now(timezone.utc).isoformat()
        action = LifecycleAction(
            position_id=pos_id,
            current_status=PositionStatus.OPENED,
            next_status=PositionStatus.WON,
            reason="settlement",
            should_execute=False,
            exit_price=1.0,
            updated_at=now2,
        )
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        # Should not raise
        brain._process_exit(action, [pos_row])
        conn.commit()

        # trade_outcomes row exists (even with NULLs for old positions)
        row = conn.execute(
            "SELECT * FROM trade_outcomes ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
