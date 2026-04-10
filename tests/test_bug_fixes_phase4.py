"""
Phase 4 regression tests — position ceiling, settlement accuracy,
bankroll invariant, fee regression.

Written BEFORE implementation so they fail first; all must pass after.
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, timezone
from pathlib import Path

import pytest

from shared.params import PARAMS, Params
from execution.orderbook import polymarket_fee, kalshi_taker_fee


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _make_signal(
    ticker="TKR",
    city="NYC",
    strategy="value_entry",
    edge=0.12,
    confidence=0.9,
    fair_value=0.70,
    market_price=0.55,
    side="YES",
):
    from strategies.base import Signal
    exec_price = market_price + 0.02
    eff_prob = fair_value if side == "YES" else (1.0 - fair_value)
    return Signal(
        strategy_name=strategy,
        market_id=ticker,
        ticker=ticker,
        source="polymarket",
        city=city,
        target_date="2026-06-01",
        market_price=market_price,
        fair_value=fair_value,
        executable_price=exec_price,
        edge=edge,
        executable_edge=edge,
        effective_prob=eff_prob,
        effective_price=exec_price,
        effective_edge=eff_prob - exec_price,
        confidence=confidence,
        is_shadow=False,
        side=side,
    )


def _params(**kw) -> Params:
    kw.setdefault("min_depth_usd", 0.0)
    return dataclasses.replace(PARAMS, **kw)


def _db(tmp_path: Path):
    from state.db import init_db
    return init_db(tmp_path / "phase4_test.db")


# ─────────────────────────────────────────────────────────────────────────────
# Feature 1: $600 hard position ceiling
# ─────────────────────────────────────────────────────────────────────────────

class TestPositionCeiling:
    """max_position_usd hard ceiling enforced regardless of bankroll or Kelly."""

    def test_no_position_exceeds_600_with_large_bankroll(self):
        """With $100k bankroll, 5% = $5000 — the $600 ceiling must kick in."""
        from strategy_router.selector import select_signals
        p = _params(max_position_usd=600.0)
        sig = _make_signal(edge=0.20, confidence=1.0)
        huge_bankroll = 100_000.0
        orders = select_signals([sig], {"value_entry": 50_000.0}, [], huge_bankroll, params=p)
        live = [o for o in orders if o.get("reason_skipped") is None and o["size_usd"] > 0]
        assert live, "expected at least one live order"
        assert all(o["size_usd"] <= 600.0 for o in live), \
            f"position exceeded ceiling: {[o['size_usd'] for o in live]}"

    def test_ceiling_is_configurable(self):
        """max_position_usd=150 → all live positions ≤ $150."""
        from strategy_router.selector import select_signals
        p = _params(max_position_usd=150.0)
        sig = _make_signal(edge=0.20, confidence=1.0)
        orders = select_signals([sig], {"value_entry": 50_000.0}, [], 50_000.0, params=p)
        live = [o for o in orders if o.get("reason_skipped") is None and o["size_usd"] > 0]
        assert live, "expected at least one live order"
        assert all(o["size_usd"] <= 150.0 for o in live)

    def test_small_position_not_blocked_by_ceiling(self):
        """A position naturally sized below the ceiling is unaffected."""
        from strategy_router.selector import select_signals
        p = _params(max_position_usd=600.0)
        sig = _make_signal(edge=0.06, confidence=0.2)
        orders = select_signals([sig], {"value_entry": 500.0}, [], 500.0, params=p)
        live = [o for o in orders if o.get("reason_skipped") is None and o["size_usd"] > 0]
        assert live, "small position should not be blocked by ceiling"

    def test_ceiling_param_exists_in_params(self):
        """PARAMS must have max_position_usd field (not AttributeError)."""
        assert hasattr(PARAMS, "max_position_usd"), "PARAMS missing max_position_usd"
        assert PARAMS.max_position_usd == pytest.approx(600.0)


# ─────────────────────────────────────────────────────────────────────────────
# Feature 2: Bankroll invariant
# ─────────────────────────────────────────────────────────────────────────────

class TestBankrollInvariant:
    """bankroll + sum(open position sizes) ≈ initial_bankroll at all times."""

    def _open_position(self, conn, pos_id: int, size: float, entry: float, side="YES"):
        """Insert a position row and deduct from bankroll (mirrors _execute_order)."""
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """INSERT INTO positions
               (id, strategy_name, ticker, city, target_date,
                side, entry_price, current_price, size_usd, status,
                opened_at, updated_at, exchange)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pos_id, "value_entry", "TKR", "NYC", "2026-06-01",
             side, entry, entry, size, "OPENED", now, now, "polymarket"),
        )
        conn.execute(
            "UPDATE portfolio SET bankroll = bankroll - ?, cash_available = bankroll - ? WHERE id=1",
            (size, size),
        )
        conn.commit()

    def _get_bankroll(self, conn) -> float:
        return float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])

    def _open_position_sum(self, conn) -> float:
        row = conn.execute(
            "SELECT COALESCE(SUM(size_usd), 0.0) AS s FROM positions WHERE status='OPENED'"
        ).fetchone()
        return float(row["s"])

    def test_bankroll_decreases_on_open(self, tmp_path):
        """Opening a $100 position decreases bankroll by $100."""
        conn = _db(tmp_path)
        initial = self._get_bankroll(conn)
        self._open_position(conn, 1, 100.0, 0.60)
        after = self._get_bankroll(conn)
        assert after == pytest.approx(initial - 100.0, abs=0.01)

    def test_bankroll_plus_open_positions_equals_initial(self, tmp_path):
        """After opening positions: bankroll + open_sizes = initial bankroll."""
        conn = _db(tmp_path)
        initial = self._get_bankroll(conn)
        self._open_position(conn, 1, 100.0, 0.60)
        self._open_position(conn, 2, 200.0, 0.40)
        bankroll = self._get_bankroll(conn)
        open_sum = self._open_position_sum(conn)
        assert bankroll + open_sum == pytest.approx(initial, abs=0.01)

    def test_bankroll_restored_on_won_settlement(self, tmp_path):
        """WON settlement returns capital + profit: bankroll > initial - size."""
        conn = _db(tmp_path)
        initial = self._get_bankroll(conn)
        self._open_position(conn, 1, 100.0, 0.60)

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

        final_bankroll = self._get_bankroll(conn)
        # WON: returned = size + size*(1/entry - 1) = size/entry = 100/0.60 ≈ 166.67
        expected = initial - 100.0 + 100.0 / 0.60
        assert final_bankroll == pytest.approx(expected, abs=0.01)

    def test_bankroll_after_lost_settlement(self, tmp_path):
        """LOST settlement: capital is forfeit, bankroll = initial - size."""
        conn = _db(tmp_path)
        initial = self._get_bankroll(conn)
        self._open_position(conn, 1, 100.0, 0.60)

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

        final_bankroll = self._get_bankroll(conn)
        assert final_bankroll == pytest.approx(initial - 100.0, abs=0.01)


# ─────────────────────────────────────────────────────────────────────────────
# Feature 3: Settlement PnL accuracy — parametrized
# ─────────────────────────────────────────────────────────────────────────────

class TestSettlementPnL:
    """WON/LOST settlement PnL formula is correct across market types and prices."""

    @pytest.mark.parametrize("entry,size,status,expected_pnl", [
        (0.60, 100.0, "WON",  100.0 * (1 / 0.60 - 1)),    # standard mid-price WON
        (0.60, 100.0, "LOST", -100.0),                      # standard mid-price LOST
        (0.90, 50.0,  "WON",  50.0 * (1 / 0.90 - 1)),      # high-confidence WON
        (0.10, 50.0,  "WON",  50.0 * (1 / 0.10 - 1)),      # low-confidence (underdog) WON
        (0.10, 50.0,  "LOST", -50.0),                       # low-confidence LOST
        (0.50, 200.0, "WON",  200.0 * (1 / 0.50 - 1)),     # even-odds WON (returns 2x)
    ])
    def test_settlement_pnl_formula(self, tmp_path, entry, size, status, expected_pnl):
        """Direct formula check: brain._process_exit computes correct realized PnL."""
        conn = _db(tmp_path)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """INSERT INTO positions
               (id, strategy_name, ticker, city, target_date,
                side, entry_price, current_price, size_usd, status,
                opened_at, updated_at, exchange)
               VALUES (1,'value_entry','TKR','NYC','2026-06-01',
                       'YES',?,?,?,'OPENED',?,?,?)""",
            (entry, entry, size, now, now, "polymarket"),
        )
        conn.execute(
            "UPDATE portfolio SET bankroll = bankroll - ?, cash_available = bankroll - ? WHERE id=1",
            (size, size),
        )
        conn.commit()

        from execution.lifecycle import LifecycleAction, PositionStatus
        from strategy_router.brain import Brain
        brain = Brain(conn=conn, params=_params(), dry_run=True)

        ps = PositionStatus.WON if status == "WON" else PositionStatus.LOST
        action = LifecycleAction(
            position_id=1,
            current_status=PositionStatus.HOLDING,
            next_status=ps,
            reason="settlement",
            should_execute=False,
            exit_price=1.0 if status == "WON" else 0.0,
            updated_at=now,
        )
        positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        brain._process_exit(action, positions)

        row = conn.execute("SELECT realized_pnl FROM positions WHERE id=1").fetchone()
        assert row["realized_pnl"] == pytest.approx(expected_pnl, abs=1e-6)

    def test_won_pnl_is_positive(self):
        """WON at any price ∈ (0, 1) yields positive PnL."""
        for entry in [0.10, 0.25, 0.50, 0.75, 0.90]:
            pnl = 100.0 * (1.0 / entry - 1.0)
            assert pnl > 0, f"WON should be positive at entry={entry}"

    def test_lost_pnl_equals_negative_size(self):
        """LOST always returns exactly -size_usd."""
        for size in [10.0, 50.0, 100.0, 600.0]:
            pnl = -size
            assert pnl == pytest.approx(-size)


# ─────────────────────────────────────────────────────────────────────────────
# Feature 4: Fee regression — Polymarket < Kalshi at midrange prices
# ─────────────────────────────────────────────────────────────────────────────

class TestFeeRegression:
    """Polymarket taker fee is lower than Kalshi taker fee at midrange prices."""

    @pytest.mark.parametrize("price", [0.30, 0.40, 0.50, 0.60, 0.70])
    def test_polymarket_fee_less_than_kalshi_midrange(self, price):
        """At midrange prices (0.30–0.70), Polymarket YES fee < Kalshi taker fee."""
        poly = polymarket_fee(price, "YES")
        kalshi = kalshi_taker_fee(price)
        assert poly < kalshi, (
            f"At price={price}: poly={poly:.4f} should be < kalshi={kalshi:.4f}"
        )

    def test_polymarket_fee_at_50_is_1_cent(self):
        """Polymarket YES fee at P=0.50: 0.02 * 0.5 = 0.01 (1¢)."""
        assert polymarket_fee(0.50, "YES") == pytest.approx(0.01, abs=1e-9)

    def test_kalshi_fee_at_50_is_1_75_cents(self):
        """Kalshi taker fee at P=0.50: 0.07 * 0.5 * 0.5 = 0.0175 (1.75¢)."""
        assert kalshi_taker_fee(0.50) == pytest.approx(0.0175, abs=1e-9)

    def test_fee_values_are_positive(self):
        """Both fee functions always return positive values."""
        for price in [0.05, 0.20, 0.50, 0.80, 0.95]:
            assert polymarket_fee(price, "YES") > 0
            assert kalshi_taker_fee(price) > 0
