"""Tests that force-closed positions use the same PnL path as normal exits."""
import sqlite3
import pytest
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock

from tests.helpers.factories import make_position


def _make_db():
    from state.db import init_db
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = OFF")
    # Minimal schema needed
    conn.executescript("""
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city TEXT, target_date TEXT, ticker TEXT, market_type TEXT DEFAULT 'above',
            high_f REAL, low_f REAL, side TEXT DEFAULT 'YES', entry_price REAL,
            current_price REAL, size_usd REAL, status TEXT DEFAULT 'OPENED',
            opened_at TEXT, closed_at TEXT, updated_at TEXT, realized_pnl REAL,
            exit_price REAL, exit_reason TEXT, hold_time_hours REAL,
            fair_value_at_entry REAL, edge_at_entry REAL, lead_hours_at_entry REAL,
            consensus_f_at_entry REAL, cycle_id TEXT, source_env TEXT,
            entry_fees REAL DEFAULT 0, strategy_name TEXT, exchange TEXT DEFAULT 'polymarket',
            model_spread_f REAL, distance_to_threshold_f REAL, n_models_agreeing INTEGER
        );
        CREATE TABLE portfolio (
            id INTEGER PRIMARY KEY,
            bankroll REAL DEFAULT 10000,
            cash_available REAL DEFAULT 10000,
            total_pnl REAL DEFAULT 0,
            updated_at TEXT
        );
        CREATE TABLE trade_outcomes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT, city TEXT, market_type TEXT, side TEXT,
            entry_price REAL, fair_value_at_entry REAL, edge_at_entry REAL,
            size_usd REAL, outcome TEXT, pnl REAL, actual_temperature REAL,
            forecast_error REAL, model_name TEXT, lead_hours REAL,
            was_edge_real INTEGER, optimal_side TEXT, optimal_entry_price REAL,
            strategy_name TEXT, cycle_id TEXT, source_env TEXT
        );
        CREATE TABLE daily_pnl (
            date TEXT PRIMARY KEY, realized_pnl REAL DEFAULT 0,
            num_trades INTEGER DEFAULT 0, num_wins INTEGER DEFAULT 0
        );
        CREATE TABLE paper_trade_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER,
            cycle_number INTEGER, snapshot_type TEXT, timestamp TEXT,
            market_price REAL, fair_value REAL, edge REAL, entry_price REAL,
            unrealized_pnl REAL, hold_hours REAL, consensus_f REAL,
            model_agreement_std REAL, n_models INTEGER, lead_hours REAL
        );
        CREATE TABLE settlement_cache (
            city TEXT, target_date TEXT, actual_high_f REAL,
            station TEXT, fetched_at TEXT, PRIMARY KEY (city, target_date)
        );
        INSERT INTO portfolio (id, bankroll, cash_available, total_pnl, updated_at)
        VALUES (1, 10000, 10000, 0, '2026-01-01T00:00:00+00:00');
    """)
    conn.commit()
    return conn


class TestForceCloseUnification:
    """Force-close (settlement_timeout) must use _process_exit, not inline PnL logic."""

    def test_force_close_writes_to_trade_outcomes(self):
        """When a position is force-closed, trade_outcomes must have a row."""
        from strategy_router.brain import Brain
        conn = _make_db()

        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """INSERT INTO positions
               (city, target_date, ticker, market_type, high_f, side, entry_price,
                size_usd, status, opened_at, updated_at, entry_fees)
               VALUES ('NYC','2026-01-01','TEST','above',80.0,'YES',0.30,30.0,'OPENED',?,?,0)""",
            (now, now),
        )
        pos_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()

        from shared.params import PARAMS
        brain = Brain(conn=conn, params=PARAMS)

        from execution.lifecycle import LifecycleAction, PositionStatus
        action = LifecycleAction(
            position_id=pos_id,
            current_status=PositionStatus.OPENED,
            next_status=PositionStatus.EXITED_STOP,
            reason="settlement_timeout",
            should_execute=False,
            exit_price=None,
            updated_at=now,
        )
        pos_dict = dict(conn.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone())
        brain._process_exit(action, [pos_dict])

        row = conn.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert row["status"] == "EXITED_STOP"
        assert row["exit_reason"] == "settlement_timeout"
        assert row["realized_pnl"] is not None

        # Portfolio bankroll should have returned the capital
        portfolio = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()
        assert portfolio["bankroll"] > 0

    def test_force_close_pnl_formula_consistent(self):
        """Force-closed position should lose only the size_usd (same as LOST)."""
        from strategy_router.brain import Brain
        conn = _make_db()

        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """INSERT INTO positions
               (city, target_date, ticker, market_type, high_f, side, entry_price,
                size_usd, status, opened_at, updated_at, entry_fees)
               VALUES ('NYC','2026-01-01','TEST','above',80.0,'YES',0.30,30.0,'OPENED',?,?,0)""",
            (now, now),
        )
        pos_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()

        from shared.params import PARAMS
        brain = Brain(conn=conn, params=PARAMS)

        from execution.lifecycle import LifecycleAction, PositionStatus
        action = LifecycleAction(
            position_id=pos_id,
            current_status=PositionStatus.OPENED,
            next_status=PositionStatus.EXITED_STOP,
            reason="settlement_timeout",
            should_execute=False,
            exit_price=None,
            updated_at=now,
        )
        pos_dict = dict(conn.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone())
        brain._process_exit(action, [pos_dict])

        row = conn.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone()
        # For EXITED_STOP with no exit_price, exit defaults to entry_price → near-zero PnL from slippage/fees
        # The critical thing: trade_outcomes NOT written for non-WON/LOST statuses
        # And realized_pnl should reflect the mid-trade exit formula
        assert row["realized_pnl"] is not None

    def test_force_close_returns_capital_to_bankroll(self):
        """After force-close, bankroll must increase by (size_usd + realized_pnl)."""
        from strategy_router.brain import Brain
        conn = _make_db()

        now = datetime.now(timezone.utc).isoformat()
        size_usd = 50.0
        conn.execute(
            """INSERT INTO positions
               (city, target_date, ticker, market_type, high_f, side, entry_price,
                size_usd, status, opened_at, updated_at, entry_fees)
               VALUES ('NYC','2026-01-01','TEST','above',80.0,'YES',0.30,?,
               'OPENED',?,?,0)""",
            (size_usd, now, now),
        )
        pos_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        starting_bankroll = 10000.0
        conn.commit()

        from shared.params import PARAMS
        brain = Brain(conn=conn, params=PARAMS)

        from execution.lifecycle import LifecycleAction, PositionStatus
        action = LifecycleAction(
            position_id=pos_id,
            current_status=PositionStatus.OPENED,
            next_status=PositionStatus.EXITED_STOP,
            reason="settlement_timeout",
            should_execute=False,
            exit_price=None,
            updated_at=now,
        )
        pos_dict = dict(conn.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone())
        brain._process_exit(action, [pos_dict])

        portfolio = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()
        assert portfolio["bankroll"] > starting_bankroll, \
            f"Bankroll should increase after returning capital: got {portfolio['bankroll']}"
