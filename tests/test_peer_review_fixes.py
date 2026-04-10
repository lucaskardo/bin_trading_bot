"""
Regression tests for 4 peer-review bug fixes:
  1. entry_fees double-counting in _process_exit (financial)
  2. Convergence exit ignores NO side (functional)
  3. KnowledgeStore queries nonexistent accuracy_stats columns (data flow)
  4. Cycle-number split across Step 0 and Step 8 (analytics)
"""
from __future__ import annotations

import dataclasses
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from shared.params import PARAMS, Params


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _db(tmp_path: Path):
    from state.db import init_db
    return init_db(tmp_path / "peer_review_test.db")


def _params(**kw) -> Params:
    kw.setdefault("min_depth_usd", 0.0)
    return dataclasses.replace(PARAMS, **kw)


def _insert_position_with_fees(conn, pos_id: int, size: float, entry: float, fees: float, side="YES"):
    """Insert a position and deduct (size + fees) from bankroll, mirroring real entry."""
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO positions
           (id, strategy_name, ticker, city, target_date,
            side, entry_price, current_price, size_usd, status,
            opened_at, updated_at, exchange, entry_fees)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (pos_id, "value_entry", "TKR", "NYC", "2026-06-01",
         side, entry, entry, size, "OPENED", now, now, "polymarket", fees),
    )
    conn.execute(
        "UPDATE portfolio SET bankroll = bankroll - ?, cash_available = bankroll - ? WHERE id=1",
        (size + fees, size + fees),
    )
    conn.commit()


def _get_bankroll(conn) -> float:
    return float(
        conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"]
    )


# ─────────────────────────────────────────────────────────────────────────────
# Bug 1: entry_fees double-counting in _process_exit
# ─────────────────────────────────────────────────────────────────────────────

class TestEntryFeesNotDoubleCounted:
    """entry_fees must be returned together with capital so bankroll stays consistent."""

    def test_entry_fees_not_double_counted_won(self, tmp_path):
        """WON: bankroll delta = (1/entry * size) - size - fees = 148 (not 146)."""
        conn = _db(tmp_path)
        initial = _get_bankroll(conn)
        _insert_position_with_fees(conn, 1, 100.0, 0.40, fees=2.0)

        from execution.lifecycle import LifecycleAction, PositionStatus
        from strategy_router.brain import Brain

        brain = Brain(conn=conn, params=_params(), dry_run=True)
        positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        action = LifecycleAction(
            position_id=1,
            current_status=PositionStatus.HOLDING,
            next_status=PositionStatus.WON,
            reason="settlement_won",
            should_execute=False,
            exit_price=1.0,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        brain._process_exit(action, positions)

        final = _get_bankroll(conn)
        # WON gross = 1/0.40 * 100 = 250; net of size+fees = 250 - 100 - 2 = 148
        expected_delta = (1.0 / 0.40 * 100.0) - 100.0 - 2.0  # 148.0
        assert final == pytest.approx(initial + expected_delta, abs=0.01), (
            f"Expected bankroll delta {expected_delta:.2f}, got {final - initial:.2f}"
        )

    def test_entry_fees_not_double_counted_lost(self, tmp_path):
        """LOST: bankroll delta = -(size + fees) = -102 (not -104)."""
        conn = _db(tmp_path)
        initial = _get_bankroll(conn)
        _insert_position_with_fees(conn, 1, 100.0, 0.40, fees=2.0)

        from execution.lifecycle import LifecycleAction, PositionStatus
        from strategy_router.brain import Brain

        brain = Brain(conn=conn, params=_params(), dry_run=True)
        positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        action = LifecycleAction(
            position_id=1,
            current_status=PositionStatus.HOLDING,
            next_status=PositionStatus.LOST,
            reason="settlement_lost",
            should_execute=False,
            exit_price=0.0,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        brain._process_exit(action, positions)

        final = _get_bankroll(conn)
        assert final == pytest.approx(initial - 102.0, abs=0.01), (
            f"Expected LOST delta -102.00, got {final - initial:.2f}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Bug 2: Convergence exit ignores NO side
# ─────────────────────────────────────────────────────────────────────────────

class TestConvergenceExitSideAware:
    """Rule 2 convergence must compare in the correct probability space per side."""

    def _pos(self, side: str = "YES", current_price: float = 0.40) -> dict:
        return {
            "id": 1,
            "city": "NYC",
            "target_date": "2026-06-01",
            "entry_price": 0.40,
            "current_price": current_price,
            "side": side,
            "high_f": 85.0,
            "low_f": None,
            "market_type": "above",
        }

    def test_convergence_exit_no_side(self):
        """NO position: convergence fires when net_exit ≈ (1 - fair_value)."""
        from strategies.value_entry import ValueEntryStrategy

        strat = ValueEntryStrategy()
        params = _params()

        # fair_value=0.40 → NO fair value = 0.60; net_exit=0.60 → gap=0.00 < 0.03
        with patch("strategies.value_entry.compute_fair_value",
                   return_value=(0.40, 72.0, 4.0, 3)), \
             patch("strategies.value_entry.get_exit_price", return_value=0.60):
            result = strat._check_exit(self._pos(side="NO", current_price=0.40), [], params)

        assert result["action"] == "exit", f"Expected exit, got: {result}"
        assert result["reason"] == "convergence"

    def test_convergence_exit_yes_side_still_works(self):
        """YES position: convergence still fires when net_exit ≈ fair_value (regression)."""
        from strategies.value_entry import ValueEntryStrategy

        strat = ValueEntryStrategy()
        params = _params()

        # fair_value=0.60; net_exit=0.60 → gap=0.00 < 0.03
        with patch("strategies.value_entry.compute_fair_value",
                   return_value=(0.60, 72.0, 4.0, 3)), \
             patch("strategies.value_entry.get_exit_price", return_value=0.60):
            result = strat._check_exit(self._pos(side="YES", current_price=0.60), [], params)

        assert result["action"] == "exit", f"Expected exit, got: {result}"
        assert result["reason"] == "convergence"


# ─────────────────────────────────────────────────────────────────────────────
# Bug 3: KnowledgeStore queries nonexistent columns
# ─────────────────────────────────────────────────────────────────────────────

def test_knowledge_store_real_schema():
    """model_exclusions() works with the real accuracy_stats schema (city, model_name, mae, n)."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE accuracy_stats (
            city TEXT, model_name TEXT, mae REAL, n INTEGER, computed_at TEXT
        )"""
    )
    # good_model: MAE=1.5, n=10
    conn.execute("INSERT INTO accuracy_stats VALUES ('SZX','good_model',1.5,10,'2026-01-01')")
    # bad_model: MAE=6.0 > 3×1.5=4.5
    conn.execute("INSERT INTO accuracy_stats VALUES ('SZX','bad_model',6.0,10,'2026-01-01')")
    conn.commit()

    from learning.knowledge_store import KnowledgeStore

    ks = KnowledgeStore(conn)
    exclusions = ks.model_exclusions("SZX")

    assert "bad_model" in exclusions, f"bad_model (MAE=6) should be excluded; got: {exclusions}"
    assert "good_model" not in exclusions, f"good_model (MAE=1.5) should not be excluded"


# ─────────────────────────────────────────────────────────────────────────────
# Bug 4: Cycle-number split across Step 0 and Step 8
# ─────────────────────────────────────────────────────────────────────────────

def test_cycle_number_consistent_across_steps(tmp_path):
    """All cycle_health rows written during one run_cycle share the same cycle_number."""
    from strategy_router.brain import Brain
    from execution.exchange_executor import PaperExecutor

    conn = _db(tmp_path)
    health_path = tmp_path / "health.json"
    brain = Brain(conn=conn, executor=PaperExecutor(), health_path=health_path, params=_params())
    initial_cycle = brain._cycle_number  # pre-run value (should be used for ALL rows)

    with patch("strategy_router.brain.compute_accuracy_stats"), \
         patch("strategy_router.brain.run_regret_analysis"), \
         patch("strategy_router.brain.run_counterfactual_analysis"), \
         patch("strategy_router.brain.compute_city_performance"), \
         patch("strategy_router.brain.write_heartbeat"), \
         patch("strategy_router.brain.archive_old_positions"), \
         patch("strategy_router.brain.archive_old_forecasts"), \
         patch("strategy_router.brain.vacuum_if_needed"):
        brain.run_cycle(markets=[], forecasts=[])

    rows = conn.execute("SELECT DISTINCT cycle_number FROM cycle_health").fetchall()
    cycle_numbers = {r[0] for r in rows}

    assert len(cycle_numbers) == 1, (
        f"Expected all cycle_health rows to share one cycle_number, got: {cycle_numbers}"
    )
    assert initial_cycle in cycle_numbers, (
        f"cycle_health should use pre-increment cycle_number {initial_cycle}, "
        f"not {cycle_numbers - {initial_cycle}}"
    )
    # Verify _cycle_number was advanced after the commit
    assert brain._cycle_number == initial_cycle + 1
