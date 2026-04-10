"""
Tests for Phase 0 dead-code wiring.
Covers the 5 items that existed in isolation but were never called by the live pipeline.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from dataclasses import replace
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock

import pytest

from shared.params import PARAMS
from shared.types import ModelForecast
from state.db import init_db, rotate_backup


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_forecast(city="NYC", target_date="2099-06-01", model="GFS",
                   high_f=75.0, members=None) -> ModelForecast:
    return ModelForecast(
        model_name=model,
        city=city,
        target_date=target_date,
        predicted_high_f=high_f,
        run_id="2099060100",
        publish_time=datetime.now(timezone.utc).isoformat(),
        source_url="test",
        fetched_at=datetime.now(timezone.utc).isoformat(),
        ensemble_members_f=members or [],
    )


def _make_market(city="NYC", target_date="2099-06-01", ticker="KXHIGHNYC-99-06-01",
                 market_price=0.45, high_f=77.0, oi=1000):
    return {
        "id": ticker, "ticker": ticker, "city": city,
        "target_date": target_date, "market_price": market_price,
        "high_f": high_f, "low_f": None, "open_interest": oi,
        "exchange": "kalshi", "market_type": "above",
        "spread": 0.05,
    }


def _make_db(tmp_path=None):
    """Create a fresh test DB in a temp directory."""
    import tempfile
    if tmp_path is None:
        td = Path(tempfile.mkdtemp())
    else:
        td = Path(tmp_path)
    return init_db(td / "test.db")


# ---------------------------------------------------------------------------
# Item 1: ensemble_std_f passed to compute_forecast_confidence
# ---------------------------------------------------------------------------

class TestEnsembleStdPassed:
    """ensemble_std_f should be computed from ModelForecast.ensemble_members_f
    and passed to compute_forecast_confidence()."""

    def test_confidence_called_with_ensemble_std_when_members_present(self, tmp_path):
        """When forecasts have ensemble members, confidence call includes ensemble_std_f."""
        from strategies.value_entry import ValueEntryStrategy
        from core.forecaster import compute_forecast_confidence

        # Forecast well below threshold — creates large NO edge that clears all filters
        members = [68.0, 69.0, 70.0, 71.0, 72.0, 73.0, 74.0, 75.0, 76.0, 77.0, 78.0]
        forecasts = [_make_forecast(members=members, high_f=73.0)]
        # Threshold 85°F, market says 35% chance of YES → NO has 65¢ but forecast says ~2%
        market = _make_market(high_f=85.0, market_price=0.35)

        conn = _make_db(tmp_path)
        strategy = ValueEntryStrategy()

        captured_kwargs = {}

        original = compute_forecast_confidence
        def mock_confidence(**kwargs):
            captured_kwargs.update(kwargs)
            return original(**kwargs)

        with patch("strategies.value_entry.compute_forecast_confidence", side_effect=mock_confidence):
            strategy.generate_signals([market], forecasts, PARAMS, conn=conn)

        assert "ensemble_std_f" in captured_kwargs, (
            "ensemble_std_f must be passed to compute_forecast_confidence()"
        )
        assert captured_kwargs["ensemble_std_f"] is not None, (
            "ensemble_std_f should be a float when ensemble members are present"
        )
        assert captured_kwargs["ensemble_std_f"] > 0, (
            "ensemble_std_f should be positive"
        )

    def test_confidence_called_with_none_ensemble_std_when_no_members(self, tmp_path):
        """When no ensemble members, ensemble_std_f=None is passed."""
        from strategies.value_entry import ValueEntryStrategy
        from core.forecaster import compute_forecast_confidence

        forecasts = [_make_forecast(members=[], high_f=73.0)]
        market = _make_market(high_f=85.0, market_price=0.35)

        conn = _make_db(tmp_path)
        strategy = ValueEntryStrategy()

        captured_kwargs = {}

        original = compute_forecast_confidence
        def mock_confidence(**kwargs):
            captured_kwargs.update(kwargs)
            return original(**kwargs)

        with patch("strategies.value_entry.compute_forecast_confidence", side_effect=mock_confidence):
            strategy.generate_signals([market], forecasts, PARAMS, conn=conn)

        # ensemble_std_f should either be None or absent when no members
        if "ensemble_std_f" in captured_kwargs:
            assert captured_kwargs["ensemble_std_f"] is None, (
                "ensemble_std_f should be None when no members available"
            )


# ---------------------------------------------------------------------------
# Item 2: ensemble_fraction_prob called as shadow log
# ---------------------------------------------------------------------------

class TestEnsembleFractionProbWired:
    """ensemble_fraction_prob should be called alongside Gaussian fair_value."""

    def test_ensemble_fraction_prob_invoked_when_members_present(self, tmp_path):
        """When forecasts have 10+ ensemble members, ensemble_fraction_prob is called."""
        import strategies.value_entry as ve_module
        from strategies.value_entry import ValueEntryStrategy
        from core.forecaster import ensemble_fraction_prob as original_efp

        # Large edge setup to ensure signal passes all filters
        members = [68.0, 69.0, 70.0, 71.0, 72.0, 73.0, 74.0, 75.0, 76.0, 77.0, 78.0,
                   69.0, 70.0, 71.0, 72.0, 73.0, 74.0, 75.0, 76.0, 77.0, 78.0, 79.0]
        forecasts = [_make_forecast(members=members, high_f=73.0)]
        market = _make_market(high_f=85.0, market_price=0.35)

        conn = _make_db(tmp_path)
        strategy = ValueEntryStrategy()

        call_count = [0]

        def spy_efp(*args, **kwargs):
            call_count[0] += 1
            return original_efp(*args, **kwargs)

        with patch.object(ve_module, "ensemble_fraction_prob", side_effect=spy_efp):
            strategy.generate_signals([market], forecasts, PARAMS, conn=conn)

        assert call_count[0] >= 1, (
            "ensemble_fraction_prob must be called when ensemble members are present"
        )

    def test_ensemble_disagree_passed_to_confidence(self, tmp_path):
        """Disagreement between Gaussian and ensemble fraction should reach confidence."""
        from strategies.value_entry import ValueEntryStrategy
        from core.forecaster import compute_forecast_confidence

        # Large edge setup to ensure signal passes all filters
        members = [68.0, 69.0, 70.0, 71.0, 72.0, 73.0, 74.0, 75.0, 76.0, 77.0, 78.0,
                   69.0, 70.0, 71.0, 72.0, 73.0, 74.0, 75.0, 76.0, 77.0, 78.0, 79.0]
        forecasts = [_make_forecast(members=members, high_f=73.0)]
        market = _make_market(high_f=85.0, market_price=0.35)

        conn = _make_db(tmp_path)
        strategy = ValueEntryStrategy()

        captured_kwargs = {}
        original = compute_forecast_confidence
        def mock_confidence(**kwargs):
            captured_kwargs.update(kwargs)
            return original(**kwargs)

        with patch("strategies.value_entry.compute_forecast_confidence", side_effect=mock_confidence):
            strategy.generate_signals([market], forecasts, PARAMS, conn=conn)

        assert "ensemble_disagree" in captured_kwargs, (
            "ensemble_disagree must be passed to compute_forecast_confidence()"
        )


# ---------------------------------------------------------------------------
# Item 3: rotate_backup called in run_once
# ---------------------------------------------------------------------------

class TestRotateBackupCalled:
    """rotate_backup must be called once per run_once() cycle."""

    def test_rotate_backup_called_during_run_once(self, tmp_path, monkeypatch):
        """run_once() should call rotate_backup before the cycle starts."""
        import main as main_module
        from state import db as db_module

        call_log = []

        def mock_rotate_backup(db_path, n_keep=5, conn=None):
            call_log.append(str(db_path))
            # return a fake path
            return tmp_path / "bot_backup_20990601_000000.db"

        # Use a real DB in tmp_path
        fake_db = tmp_path / "bot.db"
        test_conn = init_db(fake_db)

        # Patch everything that makes network calls or uses the filesystem
        monkeypatch.setattr(main_module, "_fetch_markets", lambda paper=False: [])
        monkeypatch.setattr(main_module, "_fetch_forecasts", lambda m, c, db_path=None, source_env="paper": [])
        monkeypatch.setattr(main_module, "_load_open_positions", lambda c: [])
        monkeypatch.setattr(main_module, "_settle_expired_positions", lambda c, p: ({}, []))
        monkeypatch.setattr(main_module, "startup_checks", lambda c, live=False: None)
        monkeypatch.setattr(main_module, "migrate_from_json", lambda: None)
        monkeypatch.setattr(main_module, "init_db", lambda path=None: test_conn)

        # Override DB_PATH in both the main module and state.db module
        monkeypatch.setattr(db_module, "DB_PATH", fake_db)
        monkeypatch.setattr(main_module, "DB_PATH", fake_db)

        # Patch rotate_backup in main module's namespace (imported name)
        monkeypatch.setattr(main_module, "rotate_backup", mock_rotate_backup)

        # Also patch pid lock so it doesn't fail
        monkeypatch.setattr(main_module, "_acquire_pid_lock", lambda: None)

        result = main_module.run_once(paper=True, live=False)

        assert len(call_log) == 1, (
            f"rotate_backup should be called exactly once per cycle; called {len(call_log)} times"
        )


# ---------------------------------------------------------------------------
# Item 4: trade_outcomes written on settlement
# ---------------------------------------------------------------------------

class TestTradeOutcomesRecorded:
    """brain._process_exit() must INSERT into trade_outcomes on WON/LOST."""

    def _make_brain_with_db(self):
        from strategy_router.brain import Brain
        conn = _make_db()
        brain = Brain(conn=conn, params=PARAMS, dry_run=True)
        return brain, conn

    def _insert_open_position(self, conn, pos_id=1, city="NYC", target_date="2099-06-01"):
        conn.execute("""
            INSERT INTO positions
            (id, ticker, city, target_date, market_type, side, entry_price,
             size_usd, status, opened_at, updated_at, high_f, exchange, strategy_name)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            pos_id, "KXHIGHNYC-99-06-01", city, target_date,
            "above", "YES", 0.45, 50.0, "OPENED",
            datetime.now(timezone.utc).isoformat(),
            datetime.now(timezone.utc).isoformat(),
            77.0, "kalshi", "value_entry",
        ))
        conn.execute(
            "UPDATE portfolio SET bankroll=1000, cash_available=950 WHERE id=1"
        )
        conn.commit()

    def test_trade_outcome_recorded_on_won(self):
        from execution.lifecycle import LifecycleAction, PositionStatus

        brain, conn = self._make_brain_with_db()
        self._insert_open_position(conn)

        pos = dict(conn.execute("SELECT * FROM positions WHERE id=1").fetchone())
        action = LifecycleAction(
            position_id=1,
            current_status=PositionStatus.OPENED,
            next_status=PositionStatus.WON,
            exit_price=1.0,
            reason="settlement",
            should_execute=False,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        brain._process_exit(action, [pos])

        rows = conn.execute("SELECT * FROM trade_outcomes").fetchall()
        assert len(rows) == 1, f"Expected 1 trade_outcome row on WON; got {len(rows)}"
        row = dict(rows[0])
        assert row["outcome"] == "WON"
        assert row["city"] == "NYC"
        assert row["pnl"] > 0, "WON trade should have positive PnL"

    def test_trade_outcome_recorded_on_lost(self):
        from execution.lifecycle import LifecycleAction, PositionStatus

        brain, conn = self._make_brain_with_db()
        self._insert_open_position(conn)

        pos = dict(conn.execute("SELECT * FROM positions WHERE id=1").fetchone())
        action = LifecycleAction(
            position_id=1,
            current_status=PositionStatus.OPENED,
            next_status=PositionStatus.LOST,
            exit_price=0.0,
            reason="settlement",
            should_execute=False,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        brain._process_exit(action, [pos])

        rows = conn.execute("SELECT * FROM trade_outcomes").fetchall()
        assert len(rows) == 1, f"Expected 1 trade_outcome row on LOST; got {len(rows)}"
        row = dict(rows[0])
        assert row["outcome"] == "LOST"
        assert row["pnl"] < 0, "LOST trade should have negative PnL"

    def test_no_trade_outcome_on_convergence_exit(self):
        """Mid-trade exits (not WON/LOST) should NOT write to trade_outcomes."""
        from execution.lifecycle import LifecycleAction, PositionStatus

        brain, conn = self._make_brain_with_db()
        self._insert_open_position(conn)

        pos = dict(conn.execute("SELECT * FROM positions WHERE id=1").fetchone())
        action = LifecycleAction(
            position_id=1,
            current_status=PositionStatus.OPENED,
            next_status=PositionStatus.EXITED_CONVERGENCE,
            exit_price=0.48,
            reason="convergence",
            should_execute=False,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        brain._process_exit(action, [pos])

        rows = conn.execute("SELECT * FROM trade_outcomes").fetchall()
        assert len(rows) == 0, "Non-settlement exits should not write to trade_outcomes"


# ---------------------------------------------------------------------------
# Item 5: Degraded mode when markets > 0 but forecasts == 0
# ---------------------------------------------------------------------------

class TestDegradedMode:
    """Brain should log a warning and skip signal generation when markets > 0 but no forecasts."""

    def test_degraded_mode_flag_in_result(self):
        """run_cycle with markets but zero forecasts returns degraded_mode=True."""
        from strategy_router.brain import Brain

        conn = _make_db()
        brain = Brain(conn=conn, params=PARAMS, dry_run=True)

        markets = [_make_market()]
        forecasts = []  # zero forecasts — degraded

        result = brain.run_cycle(markets=markets, forecasts=forecasts)

        assert result.get("degraded_mode") is True, (
            "run_cycle should set degraded_mode=True when markets > 0 but forecasts == 0"
        )
        assert result.get("signals_generated", 0) == 0

    def test_no_degraded_mode_when_forecasts_present(self):
        """Normal operation: degraded_mode not set when forecasts are available."""
        from strategy_router.brain import Brain

        conn = _make_db()
        brain = Brain(conn=conn, params=PARAMS, dry_run=True)

        markets = [_make_market()]
        forecasts = [_make_forecast()]

        result = brain.run_cycle(markets=markets, forecasts=forecasts)

        assert result.get("degraded_mode") is not True, (
            "degraded_mode should not be set when forecasts are present"
        )

    def test_degraded_mode_not_triggered_with_zero_markets(self):
        """Zero markets + zero forecasts is normal empty cycle, not degraded."""
        from strategy_router.brain import Brain

        conn = _make_db()
        brain = Brain(conn=conn, params=PARAMS, dry_run=True)

        result = brain.run_cycle(markets=[], forecasts=[])

        assert result.get("degraded_mode") is not True, (
            "Empty cycle (no markets, no forecasts) is not a degraded state"
        )
