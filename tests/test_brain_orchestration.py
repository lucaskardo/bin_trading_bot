"""
Phase 2f — Brain orchestration tests.

Tests cover: run_cycle return structure, halt on daily loss, signal generation
integration, exit processing, order execution, risk rejection, dry-run mode,
empty inputs, bankroll accounting, daily_pnl accumulation.
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timezone, timedelta
from typing import Any

import pytest

from execution.exchange_executor import PaperExecutor
from shared.params import Params
from shared.types import ModelForecast
from state.db import init_db
from strategies.base import Signal
from strategy_router.brain import Brain


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _db(tmp_path):
    return init_db(tmp_path / "brain.db")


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


def _forecast(city="NYC", target_date=None, predicted_high_f=75.0) -> ModelForecast:
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    return ModelForecast(
        model_name="GFS",
        city=city,
        target_date=target_date,
        predicted_high_f=predicted_high_f,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _market(city="NYC", target_date=None, market_price=0.30, high_f=75.0,
            ticker="KXHIGH-NYC-75", market_id="mkt1") -> dict[str, Any]:
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    return {
        "id": market_id,
        "ticker": ticker,
        "city": city,
        "target_date": target_date,
        "market_price": market_price,
        "high_f": high_f,
        "low_f": None,
        "market_type": "above",
        "open_interest": 1000,
        "spread": None,
        "exchange": "kalshi",
        "target_size_usd": 100.0,
    }


def _signal(market_id="mkt1", ticker="KXHIGH-NYC-75", city="NYC",
            target_date=None, side="YES", **kw) -> Signal:
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    payload = dict(
        strategy_name="value_entry",
        market_id=market_id,
        ticker=ticker,
        source="kalshi",
        city=city,
        target_date=target_date,
        market_type="above",
        high_f=75.0,
        market_price=0.30,
        fair_value=0.50,
        executable_price=0.32,
        edge=0.20,
        executable_edge=0.18,
        effective_prob=0.50,
        effective_price=0.32,
        effective_edge=0.18,
        confidence=0.8,
        consensus_f=80.0,
        agreement=2.0,
        n_models=3,
        side=side,
        execution_depth_usd=200.0,
    )
    payload.update(kw)
    return Signal(**payload)


def _insert_market(conn, market_id="mkt1", ticker="KXHIGH-NYC-75",
                   city="NYC", target_date=None, market_type="above"):
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    conn.execute(
        "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
        "VALUES (?,?,?,?,?,?)",
        (market_id, ticker, city, target_date, market_type, "kalshi"),
    )
    conn.commit()


def _insert_open_position(conn, position_id=None, ticker="KXHIGH-NYC-75",
                          city="NYC", target_date=None, side="YES",
                          entry_price=0.40, size_usd=50.0) -> int:
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "INSERT INTO positions (ticker, city, target_date, market_type, side, "
        "entry_price, size_usd, status, strategy_name, opened_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (ticker, city, target_date, "above", side,
         entry_price, size_usd, "OPENED", "value_entry", now),
    )
    conn.commit()
    return cur.lastrowid


# ─────────────────────────────────────────────────────────────────────────────
# run_cycle() — return structure
# ─────────────────────────────────────────────────────────────────────────────

class TestRunCycleReturnStructure:
    def test_returns_dict_with_required_keys(self, tmp_path):
        conn = _db(tmp_path)
        brain = Brain(conn=conn, params=_params(), dry_run=True)
        result = brain.run_cycle([], [])
        required = {
            "cycle_at", "signals_generated", "signals_executable",
            "signals_shadow", "signals_filtered", "exits",
            "scores", "allocations", "orders", "executed", "dry_run",
        }
        assert required.issubset(set(result.keys()))

    def test_empty_inputs_returns_zero_counts(self, tmp_path):
        conn = _db(tmp_path)
        brain = Brain(conn=conn, params=_params(), dry_run=True)
        result = brain.run_cycle([], [])
        assert result["signals_generated"] == 0
        assert result["signals_executable"] == 0
        assert result["exits"] == 0
        assert result["executed"] == 0

    def test_dry_run_flag_returned(self, tmp_path):
        conn = _db(tmp_path)
        brain = Brain(conn=conn, params=_params(), dry_run=True)
        assert brain.run_cycle([], [])["dry_run"] is True

    def test_live_mode_flag_returned(self, tmp_path):
        conn = _db(tmp_path)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        result = brain.run_cycle([], [])
        assert result["dry_run"] is False

    def test_experiment_capture_passes_full_market_observation_inputs(self, tmp_path, monkeypatch):
        conn = _db(tmp_path)
        brain = Brain(conn=conn, params=_params(), dry_run=True)

        class _Strategy:
            name = "value_entry"
            is_live = True
            last_rejection_counts = {}

            def generate_signals(self, markets, forecasts, params, **kwargs):
                return [_signal(market_id="mkt1", ticker="SIG-NYC-75")]

        class _DummyExperimentConn:
            def commit(self):
                return None

        captured: dict[str, Any] = {}

        def _fake_build_frontier_snapshot(**kwargs):
            captured.update(kwargs)
            return object()

        monkeypatch.setattr(brain, "strategies", [_Strategy()])
        monkeypatch.setattr("strategy_router.brain.score_all_strategies", lambda *args, **kwargs: {"value_entry": 1.0})
        monkeypatch.setattr("strategy_router.brain.allocate", lambda *args, **kwargs: {"value_entry": 100.0})
        monkeypatch.setattr("strategy_router.brain.select_signals", lambda *args, **kwargs: [])
        monkeypatch.setattr("experiments.health.is_hook_enabled", lambda cycle_number: True)
        monkeypatch.setattr("experiments.health.safe_get_experiment_connection", lambda: _DummyExperimentConn())
        monkeypatch.setattr("experiments.health.write_experiment_heartbeat", lambda *args, **kwargs: None)
        monkeypatch.setattr("experiments.health.record_capture_success", lambda: None)
        monkeypatch.setattr("experiments.storage.init_experiment_db", lambda *args, **kwargs: None)
        monkeypatch.setattr("experiments.storage.save_snapshot", lambda *args, **kwargs: None)
        monkeypatch.setattr("experiments.frontier.record_frontier_decisions", lambda *args, **kwargs: None)
        monkeypatch.setattr("experiments.types.build_frontier_snapshot", _fake_build_frontier_snapshot)

        markets = [
            _market(ticker="SIG-NYC-75", market_id="mkt1"),
            _market(ticker="OBS-LA-80", market_id="mkt-observed-only", city="LA"),
        ]
        forecasts = [_forecast()]

        brain.run_cycle(markets, forecasts)

        assert captured["markets"] == markets
        assert captured["capture_scope"] == "full_market_observation"

    def test_experiment_capture_persists_non_signal_markets_through_real_storage(self, tmp_path, monkeypatch):
        conn = _db(tmp_path)
        brain = Brain(conn=conn, params=_params(), dry_run=True)
        exp_path = tmp_path / "experiment_platform.db"
        from experiments.health import safe_get_experiment_connection as _real_safe_get_experiment_connection
        from experiments.storage import init_experiment_db as _real_init_experiment_db, load_snapshot

        class _Strategy:
            name = "value_entry"
            is_live = True
            last_rejection_counts = {}

            def generate_signals(self, markets, forecasts, params, **kwargs):
                return [_signal(market_id="mkt1", ticker="SIG-NYC-75")]

        monkeypatch.setattr(brain, "strategies", [_Strategy()])
        monkeypatch.setattr("strategy_router.brain.score_all_strategies", lambda *args, **kwargs: {"value_entry": 1.0})
        monkeypatch.setattr("strategy_router.brain.allocate", lambda *args, **kwargs: {"value_entry": 100.0})
        monkeypatch.setattr("strategy_router.brain.select_signals", lambda *args, **kwargs: [])
        monkeypatch.setenv("EXPERIMENT_INFRASTRUCTURE_ENABLED", "true")
        monkeypatch.setenv("EVAL_REPLAY_ENABLED", "false")
        monkeypatch.setattr(
            "experiments.health.safe_get_experiment_connection",
            lambda path=None: _real_safe_get_experiment_connection(exp_path),
        )
        monkeypatch.setattr(
            "experiments.storage.init_experiment_db",
            lambda path=None: _real_init_experiment_db(exp_path),
        )

        markets = [
            _market(ticker="SIG-NYC-75", market_id="mkt1"),
            _market(ticker="OBS-LA-80", market_id="mkt-observed-only", city="LA"),
        ]
        forecasts = [_forecast()]

        brain.run_cycle(markets, forecasts)

        exp_conn = __import__("experiments.storage", fromlist=["load_snapshot"]).get_experiment_connection(exp_path)
        row = exp_conn.execute(
            "SELECT snapshot_id FROM experiment_snapshots ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        assert row is not None, "expected Brain capture to persist a snapshot"

        loaded = load_snapshot(exp_conn, row["snapshot_id"])
        assert loaded is not None
        assert loaded.capture_scope == "full_market_observation"
        assert json.loads(loaded.markets_json) == markets


# ─────────────────────────────────────────────────────────────────────────────
# run_cycle() — halt on daily loss
# ─────────────────────────────────────────────────────────────────────────────

class TestRunCycleHaltOnDailyLoss:
    def test_halts_when_daily_loss_exceeded(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DAILY_LOSS_LIMIT", raising=False)
        conn = _db(tmp_path)
        # Insert a loss that exceeds the 5% default limit
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        row = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()
        bankroll = float(row["bankroll"])
        loss = bankroll * 0.10  # 10% loss > 5% limit
        conn.execute(
            "INSERT INTO daily_pnl (date, realized_pnl, num_trades, num_wins) VALUES (?,?,?,?)",
            (today, -loss, 5, 1),
        )
        conn.commit()

        brain = Brain(conn=conn, params=_params(), dry_run=True)
        result = brain.run_cycle([], [])
        assert result.get("halted") is True
        assert "halt_reason" in result
        assert result["signals_generated"] == 0

    def test_no_halt_when_loss_below_limit(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DAILY_LOSS_LIMIT", raising=False)
        conn = _db(tmp_path)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        conn.execute(
            "INSERT INTO daily_pnl (date, realized_pnl, num_trades, num_wins) VALUES (?,?,?,?)",
            (today, -5.0, 1, 0),  # small loss
        )
        conn.commit()
        brain = Brain(conn=conn, params=_params(), dry_run=True)
        result = brain.run_cycle([], [])
        assert result.get("halted") is not True


# ─────────────────────────────────────────────────────────────────────────────
# _execute_order() — DB state
# ─────────────────────────────────────────────────────────────────────────────

class TestExecuteOrderDB:
    def test_position_inserted_on_fill(self, tmp_path):
        conn = _db(tmp_path)
        _insert_market(conn)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        sig = _signal()
        random.seed(1)
        brain._execute_order({"signal": sig, "size_usd": 25.0})
        rows = conn.execute("SELECT * FROM positions").fetchall()
        assert len(rows) == 1

    def test_prediction_inserted_on_fill(self, tmp_path):
        conn = _db(tmp_path)
        _insert_market(conn)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        sig = _signal()
        random.seed(1)
        brain._execute_order({"signal": sig, "size_usd": 25.0})
        rows = conn.execute("SELECT * FROM predictions").fetchall()
        assert len(rows) >= 1

    def test_bankroll_deducted_on_fill(self, tmp_path):
        conn = _db(tmp_path)
        _insert_market(conn)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        before = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"]
        sig = _signal()
        random.seed(1)
        brain._execute_order({"signal": sig, "size_usd": 25.0})
        after = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"]
        assert float(after) < float(before)

    def test_cash_available_equals_bankroll_after_order(self, tmp_path):
        conn = _db(tmp_path)
        _insert_market(conn)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        sig = _signal()
        random.seed(1)
        brain._execute_order({"signal": sig, "size_usd": 25.0})
        row = conn.execute("SELECT bankroll, cash_available FROM portfolio WHERE id=1").fetchone()
        assert row["cash_available"] == pytest.approx(row["bankroll"], abs=0.01)

    def test_no_fill_still_records_prediction(self, tmp_path):
        """PaperExecutor 10% no-fill path: prediction still written, no position."""
        conn = _db(tmp_path)
        _insert_market(conn)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        sig = _signal()
        # seed=0: random.random() ≈ 0.0 → no-fill branch
        random.seed(0)
        brain._execute_order({"signal": sig, "size_usd": 25.0})
        preds = conn.execute("SELECT * FROM predictions").fetchall()
        assert len(preds) >= 1

    def test_position_status_is_OPENED(self, tmp_path):
        conn = _db(tmp_path)
        _insert_market(conn)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        sig = _signal()
        random.seed(1)
        brain._execute_order({"signal": sig, "size_usd": 25.0})
        rows = conn.execute("SELECT status FROM positions").fetchall()
        for row in rows:
            assert row["status"] == "OPENED"

    def test_entry_price_is_fill_price_not_signal_price(self, tmp_path):
        """entry_price must be fill_price (with slippage), not executable_price."""
        conn = _db(tmp_path)
        _insert_market(conn)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        sig = _signal(executable_price=0.40)
        brain._execute_order({"signal": sig, "size_usd": 50.0})
        row = conn.execute("SELECT entry_price FROM positions LIMIT 1").fetchone()
        if row:
            # PaperExecutor adds 1%-of-price slippage (min 1¢)
            price = 0.40
            slippage = max(0.01, price * 0.01)
            expected = min(0.99, price + slippage)
            assert row["entry_price"] == pytest.approx(expected, abs=0.005)


# ─────────────────────────────────────────────────────────────────────────────
# _execute_order() — risk guards inside execute
# ─────────────────────────────────────────────────────────────────────────────

class TestExecuteOrderRiskGuards:
    def test_city_limit_blocks_execution(self, tmp_path):
        """When city limit already reached, order must be rejected (no new position)."""
        conn = _db(tmp_path)
        _insert_market(conn)
        _insert_market(conn, market_id="mkt2", ticker="KXHIGH-NYC-76")
        # Insert positions up to the limit
        for _ in range(2):
            _insert_open_position(conn)
        params = _params(max_positions_per_city=2)
        brain = Brain(conn=conn, params=params, dry_run=False, executor=PaperExecutor())
        sig = _signal()
        random.seed(1)
        brain._execute_order({"signal": sig, "size_usd": 25.0})
        # No new position should have been added (still 2)
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM positions WHERE status='OPENED'"
        ).fetchone()["c"]
        assert count == 2

    def test_var_limit_blocks_execution(self, tmp_path):
        """Extremely tight VaR limit should reject new positions."""
        conn = _db(tmp_path)
        _insert_market(conn)
        params = _params(max_portfolio_var95_pct=0.00001)  # essentially 0
        brain = Brain(conn=conn, params=params, dry_run=False, executor=PaperExecutor())
        sig = _signal()
        random.seed(1)
        brain._execute_order({"signal": sig, "size_usd": 5000.0})
        count = conn.execute("SELECT COUNT(*) AS c FROM positions").fetchone()["c"]
        assert count == 0


# ─────────────────────────────────────────────────────────────────────────────
# _process_exit() — PnL accounting
# ─────────────────────────────────────────────────────────────────────────────

class TestProcessExitPnL:
    def _make_action(self, position_id, current_status, next_status, reason,
                     exit_price=None, should_execute=False):
        from execution.lifecycle import LifecycleAction, PositionStatus
        return LifecycleAction(
            position_id=position_id,
            current_status=PositionStatus(current_status),
            next_status=PositionStatus(next_status),
            reason=reason,
            should_execute=should_execute,
            exit_price=exit_price,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )

    def test_won_increases_bankroll(self, tmp_path):
        conn = _db(tmp_path)
        pos_id = _insert_open_position(conn, entry_price=0.30, size_usd=30.0, side="YES")
        # Update position to have current_price for PnL
        conn.execute("UPDATE positions SET current_price=1.0 WHERE id=?", (pos_id,))
        conn.commit()

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        before = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])

        positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        action = self._make_action(pos_id, "OPENED", "WON", "settlement")
        brain._process_exit(action, positions)

        after = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        assert after > before

    def test_lost_decreases_bankroll(self, tmp_path):
        conn = _db(tmp_path)
        pos_id = _insert_open_position(conn, entry_price=0.40, size_usd=40.0, side="YES")
        conn.execute("UPDATE positions SET current_price=0.0 WHERE id=?", (pos_id,))
        # Simulate bankroll deduction that would have happened on open
        conn.execute("UPDATE portfolio SET bankroll = bankroll - 40, cash_available = cash_available - 40 WHERE id=1")
        conn.commit()

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        before = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])

        positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        action = self._make_action(pos_id, "OPENED", "LOST", "settlement")
        brain._process_exit(action, positions)

        after = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        # LOST: returned = size + (-size) = 0, bankroll unchanged → same as before
        assert after == pytest.approx(before, abs=0.01)

    def test_daily_pnl_recorded_on_exit(self, tmp_path):
        conn = _db(tmp_path)
        pos_id = _insert_open_position(conn, entry_price=0.30, size_usd=30.0, side="YES")
        conn.execute("UPDATE positions SET current_price=1.0 WHERE id=?", (pos_id,))
        conn.commit()

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        action = self._make_action(pos_id, "OPENED", "WON", "settlement")
        brain._process_exit(action, positions)

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        row = conn.execute("SELECT realized_pnl FROM daily_pnl WHERE date=?", (today,)).fetchone()
        assert row is not None
        assert float(row["realized_pnl"]) > 0

    def test_position_status_updated_after_exit(self, tmp_path):
        conn = _db(tmp_path)
        pos_id = _insert_open_position(conn, entry_price=0.30, size_usd=30.0)
        conn.execute("UPDATE positions SET current_price=1.0 WHERE id=?", (pos_id,))
        conn.commit()

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        action = self._make_action(pos_id, "OPENED", "WON", "settlement")
        brain._process_exit(action, positions)

        row = conn.execute("SELECT status FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert row["status"] == "WON"

    def test_convergence_exit_books_pnl(self, tmp_path):
        conn = _db(tmp_path)
        pos_id = _insert_open_position(conn, entry_price=0.30, size_usd=30.0, side="YES")
        conn.execute("UPDATE positions SET current_price=0.55 WHERE id=?", (pos_id,))
        conn.commit()

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        action = self._make_action(
            pos_id, "OPENED", "EXITED_CONVERGENCE", "convergence",
            exit_price=0.55, should_execute=True,
        )
        brain._process_exit(action, positions)

        row = conn.execute("SELECT status, realized_pnl FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert row["status"] == "EXITED_CONVERGENCE"
        # PnL may be positive or negative depending on fee; just verify it's recorded
        assert row["realized_pnl"] is not None

    def test_process_exit_unknown_position_is_noop(self, tmp_path):
        """If position_id doesn't exist, _process_exit should not crash."""
        conn = _db(tmp_path)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        from execution.lifecycle import LifecycleAction, PositionStatus
        action = LifecycleAction(
            position_id=99999,
            current_status=PositionStatus("OPENED"),
            next_status=PositionStatus("WON"),
            reason="settlement",
            should_execute=False,
            exit_price=None,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        brain._process_exit(action, [])  # should not raise


# ─────────────────────────────────────────────────────────────────────────────
# _get_bankroll()
# ─────────────────────────────────────────────────────────────────────────────

class TestGetBankroll:
    def test_returns_initial_bankroll(self, tmp_path):
        conn = _db(tmp_path)
        brain = Brain(conn=conn, params=_params())
        br = brain._get_bankroll()
        assert br > 0.0

    def test_returns_default_when_no_portfolio_row(self, tmp_path):
        conn = _db(tmp_path)
        conn.execute("DELETE FROM portfolio WHERE id=1")
        conn.commit()
        brain = Brain(conn=conn, params=_params())
        br = brain._get_bankroll()
        assert br == pytest.approx(1000.0, abs=0.01)


# ─────────────────────────────────────────────────────────────────────────────
# run_cycle() — dry_run mode
# ─────────────────────────────────────────────────────────────────────────────

class TestRunCycleDryRun:
    def test_dry_run_does_not_write_positions(self, tmp_path):
        """In dry-run mode, no positions should be written."""
        conn = _db(tmp_path)
        _insert_market(conn)
        market = _market()
        forecast = _forecast(predicted_high_f=90.0)  # strong signal
        brain = Brain(conn=conn, params=_params(), dry_run=True)
        brain.run_cycle([market], [forecast])
        count = conn.execute("SELECT COUNT(*) AS c FROM positions").fetchone()["c"]
        assert count == 0

    def test_dry_run_counts_executable_signals(self, tmp_path):
        """Dry-run executed count equals executable signals."""
        conn = _db(tmp_path)
        _insert_market(conn)
        market = _market()
        forecast = _forecast(predicted_high_f=90.0)
        brain = Brain(conn=conn, params=_params(), dry_run=True)
        result = brain.run_cycle([market], [forecast])
        assert result["executed"] == result["signals_executable"]


class TestBrainCycleNumberSeeding:
    """Brain must seed _cycle_number from health.json on init (not always 0)."""

    def test_cycle_number_seeds_from_health_json(self, tmp_path):
        """Brain._cycle_number must read the value in health.json, not default to 0.

        Bug: brain.py did not import json at module level, so json.loads()
        raised NameError inside the try/except, silently resetting _cycle_number
        to 0 every time.  Consequence: signal_log always wrote cycle_number=0,
        making it impossible to correlate signals with cycle_history rows.
        """
        import json as _json
        hp = tmp_path / "health.json"
        hp.write_text(_json.dumps({"cycle_number": 7, "status": "healthy"}))

        conn = _db(tmp_path)
        brain = Brain(conn=conn, params=_params(), health_path=str(hp))
        assert brain._cycle_number == 7, (
            f"Brain._cycle_number should be 7 (from health.json), got {brain._cycle_number}. "
            "Check that 'import json' exists at the top of strategy_router/brain.py."
        )

    def test_cycle_number_zero_when_no_health_json(self, tmp_path):
        """Without health.json, _cycle_number should start at 0."""
        conn = _db(tmp_path)
        brain = Brain(conn=conn, params=_params(),
                      health_path=str(tmp_path / "nonexistent.json"))
        assert brain._cycle_number == 0

    def test_signal_log_records_seeded_cycle_number(self, tmp_path):
        """signal_log rows must reflect the cycle_number seeded from health.json."""
        import json as _json
        hp = tmp_path / "health.json"
        hp.write_text(_json.dumps({"cycle_number": 5}))

        conn = _db(tmp_path)
        _insert_market(conn)
        brain = Brain(conn=conn, params=_params(), health_path=str(hp))
        assert brain._cycle_number == 5

        brain.run_cycle([_market()], [_forecast(predicted_high_f=90.0)])

        rows = conn.execute(
            "SELECT DISTINCT cycle_number FROM signal_log"
        ).fetchall()
        cycle_nums = [r[0] for r in rows]
        assert 5 in cycle_nums, (
            f"signal_log should contain cycle_number=5 but got {cycle_nums}"
        )
