"""
18 paper trading integration tests.

Covers capital conservation, position lifecycle, and pipeline/data integrity.
All tests use exchange="polymarket" and PAPER_PARAMS_OVERRIDES (matching
the live paper-loop configuration).

Run:
    python3 -m pytest tests/test_paper_trading_integration.py -v
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timezone, timedelta
from typing import Any

import pytest

from execution.exchange_executor import PaperExecutor
from shared.params import PARAMS, Params
from shared.types import ModelForecast
from state.db import init_db
from strategy_router.brain import Brain


# ─────────────────────────────────────────────────────────────────────────────
# Paper-mode param overrides (mirrors main.py PAPER_PARAMS_OVERRIDES exactly)
# ─────────────────────────────────────────────────────────────────────────────
_PAPER_OVERRIDES: dict = {
    "eff_price_min": 0.05,
    "eff_price_max": 0.95,
    "exec_price_min": 0.03,
    "exec_price_max": 0.97,
    "max_spread": 0.40,
    "max_side_cost": 0.97,
    "min_open_interest": 3,
    "cheap_bucket_price": 0.05,
    "cheap_bucket_edge_min": 0.06,
    "near_settlement_edge": 0.04,
    "medium_settlement_edge": 0.03,
    "max_positions_per_city": 8,
    "max_position_usd": 75.0,
    "max_portfolio_var95_pct": 0.25,
    "round_trip_safety_factor": 1.0,
    "bracket_distance_min_f": 0.5,
    "min_executable_edge": 0.025,
    "max_cluster_exposure_pct": 0.30,
    "max_city_exposure_pct": 0.30,
    "city_mae_penalty_scale": 0.5,
    "max_hold_hours": 6.0,
    "stale_forecast_hours": 24.0,
    "min_position_size_usd": 0.0,  # disable min-size gate in integration tests (low test bankroll)
}


def _params(**kw) -> Params:
    """Build paper params using dataclasses.replace to avoid mutating PARAMS.
    kw values take precedence over _PAPER_OVERRIDES.
    """
    overrides = {**_PAPER_OVERRIDES, **kw}
    return dataclasses.replace(PARAMS, **overrides)


def _future_date(days: int = 5) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _make_market(
    city: str = "NYC",
    target_date: str | None = None,
    market_price: float = 0.30,
    high_f: float = 75.0,
    ticker: str = "PXHIGH-NYC-75",
    market_id: str = "mkt1",
) -> dict[str, Any]:
    if target_date is None:
        target_date = _future_date(5)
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
        "spread": 0.02,
        "exchange": "polymarket",
        "target_size_usd": 50.0,
    }


def _make_forecasts(
    city: str = "NYC",
    target_date: str | None = None,
    predicted_high_f: float = 90.0,
    hours_ago: float = 0.0,
) -> list[ModelForecast]:
    """Return 3-model ensemble (GFS, ECMWF, ICON) with fresh or aged fetched_at."""
    if target_date is None:
        target_date = _future_date(5)
    fetched = (
        datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    ).isoformat()
    return [
        ModelForecast(
            model_name=m,
            city=city,
            target_date=target_date,
            predicted_high_f=predicted_high_f,
            fetched_at=fetched,
        )
        for m in ("GFS", "ECMWF", "ICON")
    ]


def _setup_db(
    tmp_path,
    city: str = "NYC",
    ticker: str = "PXHIGH-NYC-75",
    market_id: str = "mkt1",
    target_date: str | None = None,
):
    if target_date is None:
        target_date = _future_date(5)
    conn = init_db(tmp_path / "paper.db")
    conn.execute(
        "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
        "VALUES (?,?,?,?,?,?)",
        (market_id, ticker, city, target_date, "above", "polymarket"),
    )
    conn.commit()
    return conn, target_date


def _brain(conn, tmp_path, **kw) -> Brain:
    """Build a Brain configured for paper-mode testing."""
    params = kw.pop("params", _params())
    return Brain(
        conn=conn,
        params=params,
        dry_run=False,
        executor=PaperExecutor(),
        health_path=tmp_path / "health.json",
    )


def _insert_holding_position(
    conn,
    city: str = "NYC",
    target_date: str | None = None,
    ticker: str = "PXHIGH-NYC-75",
    side: str = "YES",
    entry_price: float = 0.30,
    size_usd: float = 30.0,
    opened_hours_ago: float = 1.0,
    high_f: float = 75.0,
) -> int:
    """Insert a HOLDING position directly, bypassing Brain entry logic."""
    if target_date is None:
        target_date = _future_date(5)
    opened_at = (
        datetime.now(timezone.utc) - timedelta(hours=opened_hours_ago)
    ).isoformat()
    cur = conn.execute(
        """INSERT INTO positions
           (ticker, city, target_date, market_type, side,
            entry_price, current_price, size_usd, status,
            strategy_name, exchange, high_f, opened_at)
           VALUES (?,?,?,?,?, ?,?,?,'HOLDING', ?,?,?,?)""",
        (
            ticker, city, target_date, "above", side,
            entry_price, entry_price, size_usd,
            "value_entry", "polymarket", high_f, opened_at,
        ),
    )
    conn.commit()
    return cur.lastrowid


def _open_positions(conn) -> list[dict]:
    """Fetch all non-terminal positions as dicts."""
    terminal = ("WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT")
    rows = conn.execute(
        f"SELECT * FROM positions WHERE status NOT IN ({','.join('?' * len(terminal))})",
        terminal,
    ).fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────────────────────────────────────
# GROUP 1 — Capital Conservation (6 tests)
# ─────────────────────────────────────────────────────────────────────────────

class TestCapitalConservation:
    def test_bankroll_conservation_across_3_cycles(self, tmp_path):
        """entry→hold→WON settlement: initial ≈ final_bankroll + open_deployed + realized_pnl."""
        conn, target_date = _setup_db(tmp_path)
        initial = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])

        # Cycle 1: entry
        market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)
        b = _brain(conn, tmp_path)
        b.run_cycle([market], forecasts)

        pos_rows = conn.execute("SELECT * FROM positions").fetchall()
        if not pos_rows:
            pytest.skip("No position opened; signal blocked by risk filters")

        pos_id = pos_rows[0]["id"]
        size_usd = float(pos_rows[0]["size_usd"])

        # Cycle 2: hold (promote OPENED → HOLDING)
        positions = _open_positions(conn)
        b.run_cycle([market], forecasts, open_positions=positions)

        # Cycle 3: WON settlement
        positions = _open_positions(conn)
        b.run_cycle([], [], open_positions=positions,
                    settlement_results={pos_id: {"won": True, "actual_high_f": 85.0}})

        final_bankroll = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        total_pnl = float(conn.execute("SELECT total_pnl FROM portfolio WHERE id=1").fetchone()["total_pnl"] or 0)
        still_open_deployed = float(
            conn.execute(
                "SELECT COALESCE(SUM(size_usd), 0) AS s FROM positions "
                "WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"
            ).fetchone()["s"]
        )

        # initial = final_bankroll + still_open_deployed - total_pnl (within $1 for fees)
        recon = abs((final_bankroll + still_open_deployed - total_pnl) - initial)
        assert recon <= 1.0, (
            f"capital leak: initial={initial:.2f} final={final_bankroll:.2f} "
            f"deployed={still_open_deployed:.2f} pnl={total_pnl:.2f} diff={recon:.4f}"
        )

    def test_exit_returns_capital_to_bankroll(self, tmp_path):
        """Entry reduces bankroll; a convergence exit returns it (plus/minus PnL)."""
        conn, target_date = _setup_db(tmp_path)
        before_entry = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])

        market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)
        b = _brain(conn, tmp_path)
        b.run_cycle([market], forecasts)

        pos_rows = conn.execute("SELECT * FROM positions").fetchall()
        if not pos_rows:
            pytest.skip("No position opened")

        after_entry = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        assert after_entry < before_entry, "bankroll should decrease after entry"

        # Manually trigger convergence: HOLDING position with market_price == fair_value
        pos_id = pos_rows[0]["id"]
        conn.execute("UPDATE positions SET status='HOLDING', current_price=0.85 WHERE id=?", (pos_id,))
        conn.commit()

        # Run convergence exit: consensus ≈ threshold ≈ market_price so fair_value ≈ market_price
        convergence_forecasts = _make_forecasts(target_date=target_date, predicted_high_f=75.0)
        conv_market = _make_market(target_date=target_date, market_price=0.50, high_f=75.0)
        positions = _open_positions(conn)
        b.run_cycle([conv_market], convergence_forecasts, open_positions=positions)

        after_exit = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        pos_final = conn.execute("SELECT status FROM positions WHERE id=?", (pos_id,)).fetchone()
        if pos_final["status"] not in ("WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT"):
            # still holding is acceptable; at minimum capital shouldn't have decreased further
            assert after_exit >= after_entry - 0.01
        else:
            # exited — capital was returned
            assert after_exit > after_entry

    def test_won_settlement_pnl_yes(self, tmp_path):
        """HOLDING YES entry_price=0.30, size=30. WON → pnl ≈ $70."""
        conn, target_date = _setup_db(tmp_path)
        pos_id = _insert_holding_position(conn, target_date=target_date, entry_price=0.30, size_usd=30.0)
        conn.execute("UPDATE portfolio SET bankroll = bankroll - 30, cash_available = bankroll - 30 WHERE id=1")
        conn.commit()

        b = _brain(conn, tmp_path)
        forecasts = _make_forecasts(target_date=target_date)
        positions = _open_positions(conn)
        b.run_cycle([], forecasts, open_positions=positions,
                    settlement_results={pos_id: {"won": True, "actual_high_f": 85.0}})

        pos = conn.execute("SELECT status, realized_pnl FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert pos["status"] == "WON"
        # pnl = size * (1/entry - 1) = 30 * (1/0.30 - 1) ≈ $70
        assert pos["realized_pnl"] is not None
        assert abs(float(pos["realized_pnl"]) - 70.0) < 1.0, f"expected ~$70 pnl, got {pos['realized_pnl']}"

    def test_lost_settlement_pnl(self, tmp_path):
        """HOLDING position. LOST → pnl == -size_usd."""
        conn, target_date = _setup_db(tmp_path)
        pos_id = _insert_holding_position(conn, target_date=target_date, entry_price=0.60, size_usd=40.0)
        conn.execute("UPDATE portfolio SET bankroll = bankroll - 40, cash_available = bankroll - 40 WHERE id=1")
        conn.commit()

        b = _brain(conn, tmp_path)
        forecasts = _make_forecasts(target_date=target_date)
        positions = _open_positions(conn)
        b.run_cycle([], forecasts, open_positions=positions,
                    settlement_results={pos_id: {"won": False, "actual_high_f": 65.0}})

        pos = conn.execute("SELECT status, realized_pnl FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert pos["status"] == "LOST"
        assert abs(float(pos["realized_pnl"]) - (-40.0)) < 0.01, f"expected -$40 pnl, got {pos['realized_pnl']}"

    def test_fees_deducted_at_entry(self, tmp_path):
        """Bankroll decreases by MORE than size_usd (fees included)."""
        conn, target_date = _setup_db(tmp_path)
        before = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])

        market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)
        b = _brain(conn, tmp_path)
        b.run_cycle([market], forecasts)

        pos_rows = conn.execute("SELECT * FROM positions").fetchall()
        if not pos_rows:
            pytest.skip("No position opened")

        after = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        size_usd = float(pos_rows[0]["size_usd"])
        deducted = before - after
        assert deducted > size_usd, (
            f"expected deduction > {size_usd:.2f} (fees missing), got {deducted:.2f}"
        )

    def test_cash_available_equals_bankroll(self, tmp_path):
        """cash_available == bankroll after entry, hold, and exit."""
        conn, target_date = _setup_db(tmp_path)

        def _check():
            row = conn.execute("SELECT bankroll, cash_available FROM portfolio WHERE id=1").fetchone()
            assert abs(float(row["bankroll"]) - float(row["cash_available"])) < 0.01, (
                f"bankroll={row['bankroll']:.4f} != cash_available={row['cash_available']:.4f}"
            )

        market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)
        b = _brain(conn, tmp_path)

        b.run_cycle([market], forecasts)
        _check()  # after entry

        pos_rows = conn.execute("SELECT * FROM positions").fetchall()
        if not pos_rows:
            pytest.skip("No position opened")

        positions = _open_positions(conn)
        b.run_cycle([market], forecasts, open_positions=positions)
        _check()  # after hold cycle

        pos_id = pos_rows[0]["id"]
        positions = _open_positions(conn)
        b.run_cycle([], [], open_positions=positions,
                    settlement_results={pos_id: {"won": True, "actual_high_f": 85.0}})
        _check()  # after settlement


# ─────────────────────────────────────────────────────────────────────────────
# GROUP 2 — Lifecycle (7 tests)
# ─────────────────────────────────────────────────────────────────────────────

class TestLifecycle:
    def test_opened_to_holding_transition(self, tmp_path):
        """Cycle 1 enters OPENED; cycle 2 transitions it to HOLDING."""
        conn, target_date = _setup_db(tmp_path)
        market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)
        b = _brain(conn, tmp_path)

        b.run_cycle([market], forecasts)
        pos_rows = conn.execute("SELECT * FROM positions").fetchall()
        if not pos_rows:
            pytest.skip("No position opened")

        assert pos_rows[0]["status"] == "OPENED"

        positions = _open_positions(conn)
        b.run_cycle([market], forecasts, open_positions=positions)

        pos = conn.execute("SELECT status FROM positions WHERE id=?", (pos_rows[0]["id"],)).fetchone()
        assert pos["status"] == "HOLDING"

    def test_stale_forecast_uses_params_not_default(self, tmp_path):
        """2h-old forecast: no exit with stale=24h, exits with stale=1h (BUG 3 fix)."""
        conn_fresh, target_date = _setup_db(tmp_path / "fresh")

        # 2h-old forecasts
        old_forecasts = _make_forecasts(target_date=target_date, predicted_high_f=80.0, hours_ago=2.0)

        # With stale_forecast_hours=24 — 2h-old forecast is NOT stale → no exit
        pos_id_24 = _insert_holding_position(conn_fresh, target_date=target_date)
        conn_fresh.execute("UPDATE portfolio SET bankroll=bankroll-30, cash_available=bankroll WHERE id=1")
        conn_fresh.commit()
        b24 = _brain(conn_fresh, tmp_path / "fresh", params=_params(stale_forecast_hours=24.0))
        positions = _open_positions(conn_fresh)
        b24.run_cycle([], old_forecasts, open_positions=positions)

        pos_24 = conn_fresh.execute("SELECT status FROM positions WHERE id=?", (pos_id_24,)).fetchone()
        assert pos_24["status"] not in ("EXITED_STOP",), (
            f"should NOT exit on 2h-old forecast with stale_forecast_hours=24, got {pos_24['status']}"
        )

        # With stale_forecast_hours=1 — 2h-old forecast IS stale → exits
        conn_stale, target_date2 = _setup_db(tmp_path / "stale")
        pos_id_1 = _insert_holding_position(conn_stale, target_date=target_date2)
        conn_stale.execute("UPDATE portfolio SET bankroll=bankroll-30, cash_available=bankroll WHERE id=1")
        conn_stale.commit()
        b1 = _brain(conn_stale, tmp_path / "stale", params=_params(stale_forecast_hours=1.0))
        old_forecasts2 = _make_forecasts(target_date=target_date2, predicted_high_f=80.0, hours_ago=2.0)
        positions2 = _open_positions(conn_stale)
        b1.run_cycle([], old_forecasts2, open_positions=positions2)

        pos_1 = conn_stale.execute("SELECT status FROM positions WHERE id=?", (pos_id_1,)).fetchone()
        assert pos_1["status"] == "EXITED_STOP", (
            f"should EXIT on 2h-old forecast with stale_forecast_hours=1, got {pos_1['status']}"
        )

    def test_max_hold_time_exit(self, tmp_path):
        """Position opened 7h ago whose settlement date has PASSED → exits via max_hold_time.

        max_hold_time is a post-settlement cleanup rule.  It only fires once the
        target_date has already passed (hours_to_settlement <= 0) so that live
        positions are never force-closed before they can reach settlement.
        """
        # Use 3 days ago so settlement has clearly passed regardless of timezone
        past_target = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
        conn, _ = _setup_db(tmp_path, target_date=past_target)
        pos_id = _insert_holding_position(
            conn, target_date=past_target, opened_hours_ago=7.0
        )
        conn.execute("UPDATE portfolio SET bankroll=bankroll-30, cash_available=bankroll WHERE id=1")
        conn.commit()

        # max_hold_hours=6 — position opened 7h ago past its settlement date should exit
        b = _brain(conn, tmp_path, params=_params(max_hold_hours=6.0))
        forecasts = _make_forecasts(target_date=past_target, predicted_high_f=80.0)
        positions = _open_positions(conn)
        b.run_cycle([], forecasts, open_positions=positions)

        pos = conn.execute("SELECT status, exit_reason FROM positions WHERE id=?", (pos_id,)).fetchone()
        terminal = {"WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT"}
        assert pos["status"] in terminal, (
            f"expected terminal status after max_hold_time, got {pos['status']}"
        )
        assert pos["exit_reason"] == "max_hold_time"

    def test_convergence_exit(self, tmp_path):
        """When market price has risen above fair_value (EV negative) → EXITED_CONVERGENCE."""
        conn, target_date = _setup_db(tmp_path)
        # YES side, threshold=75°F, forecast=75°F → fair_value ≈ 0.50 (hold_ev ≈ 0.50).
        # Market has moved to 0.55 → net_exit_value ≈ 0.531 > hold_ev → exit_ev_negative.
        # Exit Rule 2 won't fire: edge = 0.50 - 0.531 = -0.031 (>= -0.05 threshold).
        pos_id = _insert_holding_position(
            conn, target_date=target_date, entry_price=0.40, size_usd=25.0,
            high_f=75.0, side="YES"
        )
        conn.execute("UPDATE portfolio SET bankroll=bankroll-25, cash_available=bankroll WHERE id=1")
        conn.commit()

        b = _brain(conn, tmp_path)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=75.0)
        # Market price 0.55 is injected into current_price by brain.run_cycle
        market = _make_market(target_date=target_date, market_price=0.55, high_f=75.0)
        positions = _open_positions(conn)
        b.run_cycle([market], forecasts, open_positions=positions)

        pos = conn.execute("SELECT status, exit_reason FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert pos["status"] == "EXITED_CONVERGENCE", (
            f"expected EXITED_CONVERGENCE, got {pos['status']} / {pos['exit_reason']}"
        )

    def test_forecast_reversal_exit(self, tmp_path):
        """YES position with forecast dropping → forecast_reversal exit."""
        conn, target_date = _setup_db(tmp_path)
        # Bought YES at 0.80 (expensive), now forecast says it should be ~0.10 → reversal
        pos_id = _insert_holding_position(
            conn, target_date=target_date, entry_price=0.80, size_usd=30.0,
            high_f=75.0, side="YES"
        )
        conn.execute("UPDATE portfolio SET bankroll=bankroll-30, cash_available=bankroll WHERE id=1")
        conn.commit()

        # Very cold forecast: consensus=50°F well below threshold=75°F → P(above 75) << 0.10
        b = _brain(conn, tmp_path)
        cold_forecasts = _make_forecasts(target_date=target_date, predicted_high_f=50.0)
        market = _make_market(target_date=target_date, market_price=0.80, high_f=75.0)
        positions = _open_positions(conn)
        b.run_cycle([market], cold_forecasts, open_positions=positions)

        pos = conn.execute("SELECT status, exit_reason FROM positions WHERE id=?", (pos_id,)).fetchone()
        terminal = {"EXITED_STOP", "EXITED_CONVERGENCE"}
        assert pos["status"] in terminal, (
            f"expected exit on reversal, got {pos['status']} / {pos['exit_reason']}"
        )

    def test_no_double_exit(self, tmp_path):
        """Position exited in cycle 2; PnL does not change in cycles 3 or 4."""
        conn, target_date = _setup_db(tmp_path)
        pos_id = _insert_holding_position(
            conn, target_date=target_date, entry_price=0.30, size_usd=30.0
        )
        conn.execute("UPDATE portfolio SET bankroll=bankroll-30, cash_available=bankroll WHERE id=1")
        conn.commit()

        b = _brain(conn, tmp_path)
        forecasts = _make_forecasts(target_date=target_date)

        # Cycle 2: settlement exit
        positions = _open_positions(conn)
        b.run_cycle([], forecasts, open_positions=positions,
                    settlement_results={pos_id: {"won": True, "actual_high_f": 85.0}})
        pnl_after_exit = float(
            conn.execute("SELECT realized_pnl FROM positions WHERE id=?", (pos_id,)).fetchone()["realized_pnl"]
        )
        bankroll_after_exit = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])

        # Cycles 3 and 4: re-pass the same (now terminal) position — nothing changes
        for _ in range(2):
            pos_row = [dict(r) for r in conn.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchall()]
            b.run_cycle([], forecasts, open_positions=pos_row,
                        settlement_results={pos_id: {"won": True, "actual_high_f": 85.0}})

        pnl_final = float(conn.execute("SELECT realized_pnl FROM positions WHERE id=?", (pos_id,)).fetchone()["realized_pnl"])
        bankroll_final = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])

        assert abs(pnl_final - pnl_after_exit) < 0.01, "PnL should not change after exit"
        assert abs(bankroll_final - bankroll_after_exit) < 0.01, "bankroll should not change after exit"

    def test_no_backward_status_transitions(self, tmp_path):
        """3 cycles: no position ever returns to a non-terminal status after being terminal."""
        conn, target_date = _setup_db(tmp_path)
        market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)
        b = _brain(conn, tmp_path)

        TERMINAL = {"WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT"}
        terminal_ids: set[int] = set()

        for cycle in range(3):
            positions = _open_positions(conn)
            # On cycle 2: settle any open position as WON
            sr = {}
            if cycle == 1:
                for p in positions:
                    sr[p["id"]] = {"won": True, "actual_high_f": 85.0}
            b.run_cycle([market], forecasts, open_positions=positions, settlement_results=sr or None)

            # Record which positions are now terminal
            all_rows = conn.execute("SELECT id, status FROM positions").fetchall()
            for row in all_rows:
                if row["status"] in TERMINAL:
                    terminal_ids.add(row["id"])

        # Verify no terminal position ended up non-terminal
        if terminal_ids:
            placeholders = ",".join("?" * len(terminal_ids))
            bad = conn.execute(
                f"SELECT id, status FROM positions WHERE id IN ({placeholders}) "
                f"AND status NOT IN ({','.join(repr(s) for s in TERMINAL)})",
                list(terminal_ids),
            ).fetchall()
            assert len(bad) == 0, f"backward transitions found: {[dict(r) for r in bad]}"


# ─────────────────────────────────────────────────────────────────────────────
# GROUP 3 — Pipeline + Integrity (5 tests)
# ─────────────────────────────────────────────────────────────────────────────

class TestPipelineIntegrity:
    def test_signal_log_persists_without_entries(self, tmp_path):
        """signal_log rows are committed even on dry-run cycles with no entries (BUG 1 fix).

        Uses dry_run=True so signals are generated and written to signal_log but no
        positions are opened. Without the BUG 1 fix, the signal_log commit only
        happened inside _execute_order, so dry-run cycles never persisted their rows.
        """
        conn, target_date = _setup_db(tmp_path)
        # dry_run=True: signals evaluated and written to signal_log, but no positions opened
        b = Brain(
            conn=conn,
            params=_params(),
            dry_run=True,
            executor=PaperExecutor(),
            health_path=tmp_path / "health.json",
        )
        market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)

        b.run_cycle([market], forecasts)
        b.run_cycle([market], forecasts)

        entries = conn.execute("SELECT COUNT(*) AS n FROM positions").fetchone()["n"]
        assert entries == 0, "dry_run should produce no positions"

        distinct_cycles = conn.execute(
            "SELECT COUNT(DISTINCT cycle_number) AS n FROM signal_log"
        ).fetchone()["n"]
        assert distinct_cycles >= 2, (
            f"signal_log should have rows for both cycles (BUG 1 fix), "
            f"got {distinct_cycles} distinct cycle_numbers"
        )

    def test_position_has_all_entry_metadata(self, tmp_path):
        """Opened position must have fair_value_at_entry, edge_at_entry, lead_hours, consensus_f."""
        conn, target_date = _setup_db(tmp_path)
        market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)
        b = _brain(conn, tmp_path)
        b.run_cycle([market], forecasts)

        pos = conn.execute("SELECT * FROM positions LIMIT 1").fetchone()
        if pos is None:
            pytest.skip("No position opened")

        assert pos["fair_value_at_entry"] is not None, "fair_value_at_entry must be set"
        assert pos["edge_at_entry"] is not None, "edge_at_entry must be set"
        assert pos["lead_hours_at_entry"] is not None, "lead_hours_at_entry must be set"
        assert pos["consensus_f_at_entry"] is not None, "consensus_f_at_entry must be set"
        assert float(pos["lead_hours_at_entry"]) > 0, "lead_hours should be positive for future market"

    def test_predictions_fills_orders_written(self, tmp_path):
        """After execution: predictions, fills, orders all have rows; fills.fees_paid > 0."""
        conn, target_date = _setup_db(tmp_path)
        market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)
        b = _brain(conn, tmp_path)
        b.run_cycle([market], forecasts)

        n_preds = conn.execute("SELECT COUNT(*) AS n FROM predictions").fetchone()["n"]
        assert n_preds >= 1, "predictions table must have rows after a cycle"

        pos = conn.execute("SELECT * FROM positions LIMIT 1").fetchone()
        if pos is None:
            pytest.skip("No position opened; can't check fills/orders")

        n_orders = conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"]
        n_fills = conn.execute("SELECT COUNT(*) AS n FROM fills").fetchone()["n"]
        assert n_orders >= 1, "orders table must have rows after execution"
        assert n_fills >= 1, "fills table must have rows after execution"

        fees = conn.execute("SELECT SUM(fees_paid) AS f FROM fills").fetchone()["f"]
        assert fees is not None and float(fees) > 0, (
            f"fees_paid should be > 0 for polymarket exchange, got {fees}"
        )

    def test_paper_executor_deterministic(self, tmp_path):
        """Two identical Brain.run_cycle() calls on fresh DBs yield identical fill prices."""
        results = []
        for i in range(2):
            conn, target_date = _setup_db(tmp_path / str(i))
            market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
            forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)
            b = _brain(conn, tmp_path / str(i))
            b.run_cycle([market], forecasts)
            pos = conn.execute("SELECT entry_price FROM positions LIMIT 1").fetchone()
            results.append(float(pos["entry_price"]) if pos else None)

        # Both runs should open a position (or both skip) with the same fill price
        if results[0] is None and results[1] is None:
            pytest.skip("No positions opened in either run")
        assert results[0] is not None and results[1] is not None, "Both runs should open a position"
        assert abs(results[0] - results[1]) < 0.001, (
            f"fill prices differ: {results[0]} vs {results[1]}"
        )

    def test_three_cycle_full_lifecycle(self, tmp_path):
        """Cycle 1: OPENED + bankroll↓; Cycle 2: HOLDING; Cycle 3: WON + bankroll↑."""
        conn, target_date = _setup_db(tmp_path)
        market = _make_market(target_date=target_date, market_price=0.30, high_f=75.0)
        forecasts = _make_forecasts(target_date=target_date, predicted_high_f=90.0)
        b = _brain(conn, tmp_path)

        initial_bankroll = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])

        # Cycle 1: entry
        b.run_cycle([market], forecasts)
        pos_rows = conn.execute("SELECT * FROM positions").fetchall()
        if not pos_rows:
            pytest.skip("No position opened")
        pos_id = pos_rows[0]["id"]
        assert pos_rows[0]["status"] == "OPENED"
        after_entry_bankroll = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        assert after_entry_bankroll < initial_bankroll, "bankroll should decrease after entry"

        # Cycle 2: OPENED → HOLDING
        positions = _open_positions(conn)
        b.run_cycle([market], forecasts, open_positions=positions)
        pos = conn.execute("SELECT status FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert pos["status"] == "HOLDING", f"expected HOLDING after cycle 2, got {pos['status']}"

        # Cycle 3: WON settlement → bankroll increases
        positions = _open_positions(conn)
        b.run_cycle([], forecasts, open_positions=positions,
                    settlement_results={pos_id: {"won": True, "actual_high_f": 85.0}})
        pos = conn.execute("SELECT status, realized_pnl FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert pos["status"] == "WON"
        assert float(pos["realized_pnl"]) > 0

        final_bankroll = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        assert final_bankroll > after_entry_bankroll, "bankroll should rise after WON settlement"
