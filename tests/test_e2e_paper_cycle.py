"""
Phase 4a — End-to-end paper cycle integration tests.

Tests the full cycle from signal generation to order execution to exit:
  1. Set up DB with markets + forecasts
  2. Brain.run_cycle() generates a signal and executes it
  3. Position is in DB
  4. Simulate settlement result
  5. Second run_cycle() exits the position and books PnL
"""

from __future__ import annotations

import random
from datetime import datetime, timezone, timedelta
from typing import Any

import pytest

from execution.exchange_executor import PaperExecutor
from shared.params import Params
from shared.types import ModelForecast
from state.db import init_db
from strategy_router.brain import Brain


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _future_date(days=5) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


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
    p.min_position_size_usd = 0.0  # disable min-size gate in e2e tests (low test bankroll)
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def _make_market(city="NYC", target_date=None, market_price=0.30, high_f=75.0,
                 ticker="KXHIGH-NYC-75", market_id="mkt1") -> dict[str, Any]:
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
        "spread": None,
        "exchange": "kalshi",
        "target_size_usd": 100.0,
    }


def _make_forecast(city="NYC", target_date=None, predicted_high_f=90.0) -> ModelForecast:
    if target_date is None:
        target_date = _future_date(5)
    return ModelForecast(
        model_name="GFS",
        city=city,
        target_date=target_date,
        predicted_high_f=predicted_high_f,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _setup_db(tmp_path, market_id="mkt1", ticker="KXHIGH-NYC-75",
              city="NYC", target_date=None, market_type="above"):
    if target_date is None:
        target_date = _future_date(5)
    conn = init_db(tmp_path / "e2e.db")
    conn.execute(
        "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
        "VALUES (?,?,?,?,?,?)",
        (market_id, ticker, city, target_date, market_type, "kalshi"),
    )
    conn.commit()
    return conn, target_date


# ─────────────────────────────────────────────────────────────────────────────
# Full cycle: signal → execution → position in DB
# ─────────────────────────────────────────────────────────────────────────────

class TestFullCycleSignalToPosition:
    def test_strong_edge_generates_executable_signal(self, tmp_path):
        """Consensus 15°F above threshold with market at 0.30 → executable signal."""
        conn, target_date = _setup_db(tmp_path)
        market = _make_market(market_price=0.30, high_f=75.0, target_date=target_date)
        forecast = _make_forecast(predicted_high_f=90.0, target_date=target_date)

        brain = Brain(conn=conn, params=_params(), dry_run=True)
        result = brain.run_cycle([market], [forecast])

        assert result["signals_generated"] >= 1
        assert result["signals_executable"] >= 1

    def test_executed_signal_writes_position(self, tmp_path):
        """Non-dry-run cycle with strong edge should write a position to DB."""
        conn, target_date = _setup_db(tmp_path)
        market = _make_market(market_price=0.30, high_f=75.0, target_date=target_date)
        forecast = _make_forecast(predicted_high_f=90.0, target_date=target_date)

        random.seed(1)  # deterministic fill
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        result = brain.run_cycle([market], [forecast])

        positions = conn.execute("SELECT * FROM positions").fetchall()
        assert len(positions) >= 1

    def test_position_has_correct_city(self, tmp_path):
        conn, target_date = _setup_db(tmp_path)
        market = _make_market(city="NYC", market_price=0.30, high_f=75.0,
                              target_date=target_date)
        forecast = _make_forecast(city="NYC", predicted_high_f=90.0,
                                  target_date=target_date)

        random.seed(1)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        brain.run_cycle([market], [forecast])

        pos = conn.execute("SELECT city FROM positions LIMIT 1").fetchone()
        if pos:
            assert pos["city"] == "NYC"

    def test_bankroll_decreases_after_execution(self, tmp_path):
        conn, target_date = _setup_db(tmp_path)
        before = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])

        market = _make_market(market_price=0.30, high_f=75.0, target_date=target_date)
        forecast = _make_forecast(predicted_high_f=90.0, target_date=target_date)

        random.seed(1)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        brain.run_cycle([market], [forecast])

        after = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        positions = conn.execute("SELECT * FROM positions").fetchall()
        if positions:
            assert after < before

    def test_no_position_when_no_edge(self, tmp_path):
        """Market at fair value → no edge → no position."""
        conn, target_date = _setup_db(tmp_path)
        # consensus=75 matches market threshold → ~50% prob, market also at 0.50 → no edge
        market = _make_market(market_price=0.50, high_f=75.0, target_date=target_date)
        forecast = _make_forecast(predicted_high_f=75.0, target_date=target_date)

        random.seed(1)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        brain.run_cycle([market], [forecast])

        positions = conn.execute("SELECT * FROM positions").fetchall()
        assert len(positions) == 0

    def test_prediction_row_always_written(self, tmp_path):
        """A prediction row should be written even if no position is opened."""
        conn, target_date = _setup_db(tmp_path)
        market = _make_market(market_price=0.30, high_f=75.0, target_date=target_date)
        forecast = _make_forecast(predicted_high_f=90.0, target_date=target_date)

        random.seed(1)
        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        brain.run_cycle([market], [forecast])

        predictions = conn.execute("SELECT * FROM predictions").fetchall()
        assert len(predictions) >= 1


# ─────────────────────────────────────────────────────────────────────────────
# Full cycle: position → settlement → PnL booking
# ─────────────────────────────────────────────────────────────────────────────

class TestFullCycleSettlement:
    def _open_position(self, conn, target_date, ticker="KXHIGH-NYC-75",
                       city="NYC", entry_price=0.30, size_usd=30.0, side="YES") -> int:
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

    def test_won_settlement_closes_position(self, tmp_path):
        """WON settlement → position closed, bankroll increased."""
        conn, target_date = _setup_db(tmp_path, target_date=_future_date(2))
        pos_id = self._open_position(conn, target_date)
        # Deduct bankroll as if we opened normally
        conn.execute("UPDATE portfolio SET bankroll = bankroll - 30 WHERE id=1")
        conn.commit()

        before = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        settlement_results = {pos_id: {"won": True, "actual_high_f": 85.0}}

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        open_positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        brain.run_cycle([], [], open_positions=open_positions,
                        settlement_results=settlement_results)

        after = float(conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"])
        assert after > before

        pos = conn.execute("SELECT status FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert pos["status"] == "WON"

    def test_lost_settlement_closes_position(self, tmp_path):
        conn, target_date = _setup_db(tmp_path, target_date=_future_date(2))
        pos_id = self._open_position(conn, target_date, entry_price=0.40, size_usd=40.0)
        conn.execute("UPDATE portfolio SET bankroll = bankroll - 40 WHERE id=1")
        conn.commit()

        settlement_results = {pos_id: {"won": False, "actual_high_f": 65.0}}

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        open_positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        brain.run_cycle([], [], open_positions=open_positions,
                        settlement_results=settlement_results)

        pos = conn.execute("SELECT status FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert pos["status"] == "LOST"

    def test_daily_pnl_recorded_after_settlement(self, tmp_path):
        conn, target_date = _setup_db(tmp_path, target_date=_future_date(2))
        pos_id = self._open_position(conn, target_date, entry_price=0.30, size_usd=30.0)
        settlement_results = {pos_id: {"won": True, "actual_high_f": 85.0}}

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        open_positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        brain.run_cycle([], [], open_positions=open_positions,
                        settlement_results=settlement_results)

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        row = conn.execute("SELECT realized_pnl, num_wins FROM daily_pnl WHERE date=?",
                           (today,)).fetchone()
        assert row is not None
        assert float(row["realized_pnl"]) > 0
        assert row["num_wins"] == 1


# ─────────────────────────────────────────────────────────────────────────────
# Multi-city diversification
# ─────────────────────────────────────────────────────────────────────────────

class TestMultiCityDiversification:
    def test_two_city_signals_both_executable(self, tmp_path):
        """Two markets in different cities both generate executable signals."""
        conn = init_db(tmp_path / "e2e_multi.db")
        date = _future_date(5)
        for market_id, ticker, city in [
            ("mkt1", "KXHIGH-NYC-75", "NYC"),
            ("mkt2", "KXHIGH-BOS-75", "BOS"),
        ]:
            conn.execute(
                "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
                "VALUES (?,?,?,?,?,?)",
                (market_id, ticker, city, date, "above", "kalshi"),
            )
        conn.commit()

        markets = [
            _make_market(city="NYC", target_date=date, market_price=0.30, high_f=75.0,
                         ticker="KXHIGH-NYC-75", market_id="mkt1"),
            _make_market(city="BOS", target_date=date, market_price=0.30, high_f=75.0,
                         ticker="KXHIGH-BOS-75", market_id="mkt2"),
        ]
        forecasts = [
            _make_forecast(city="NYC", target_date=date, predicted_high_f=90.0),
            _make_forecast(city="BOS", target_date=date, predicted_high_f=90.0),
        ]

        brain = Brain(conn=conn, params=_params(), dry_run=True)
        result = brain.run_cycle(markets, forecasts)

        assert result["signals_generated"] >= 2

    def test_city_limit_prevents_too_many_positions(self, tmp_path):
        """With max_positions_per_city=1, second signal for same city is rejected."""
        conn = init_db(tmp_path / "e2e_limit.db")
        date = _future_date(5)
        for i, ticker in enumerate(["KXHIGH-NYC-75", "KXHIGH-NYC-80"]):
            conn.execute(
                "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
                "VALUES (?,?,?,?,?,?)",
                (f"mkt{i}", ticker, "NYC", date, "above", "kalshi"),
            )
        conn.commit()

        # Pre-insert an open position to hit the city limit
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO positions (ticker, city, target_date, market_type, side, "
            "entry_price, size_usd, status, strategy_name, opened_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("KXHIGH-NYC-75", "NYC", date, "above", "YES", 0.30, 25.0, "OPENED", "value_entry", now),
        )
        conn.commit()

        markets = [
            _make_market(city="NYC", target_date=date, market_price=0.30, high_f=80.0,
                         ticker="KXHIGH-NYC-80", market_id="mkt1"),
        ]
        forecasts = [_make_forecast(city="NYC", target_date=date, predicted_high_f=95.0)]

        random.seed(1)
        brain = Brain(conn=conn, params=_params(max_positions_per_city=1),
                      dry_run=False, executor=PaperExecutor())
        brain.run_cycle(markets, forecasts)

        # Should still be 1 position (city limit blocks the new one)
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM positions WHERE status='OPENED'"
        ).fetchone()["c"]
        assert count == 1


# ─────────────────────────────────────────────────────────────────────────────
# _settle_expired_positions → brain.run_cycle pipeline
# ─────────────────────────────────────────────────────────────────────────────

class TestSettleExpiredPositionsPipeline:
    """Tests main._settle_expired_positions feeding results into brain.run_cycle."""

    def _insert_position(self, conn, target_date: str, city="NYC",
                         side="YES", entry_price=0.40, size_usd=40.0,
                         high_f=70.0, market_type="above") -> int:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "INSERT INTO positions (ticker, city, target_date, market_type, side, "
            "entry_price, size_usd, status, strategy_name, opened_at, high_f) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("TEST-TICKER", city, target_date, market_type, side,
             entry_price, size_usd, "HOLDING", "value_entry", now, high_f),
        )
        conn.commit()
        return cur.lastrowid

    def test_expired_won_position_settles_to_won(self, tmp_path):
        """Expired position with actual temp above threshold settles to WON."""
        from datetime import date, timedelta
        from unittest.mock import patch
        from main import _settle_expired_positions, _load_open_positions
        from execution.exchange_executor import PaperExecutor

        yesterday = (date.today() - timedelta(days=1)).isoformat()
        conn = init_db(tmp_path / "settle_test.db")
        pos_id = self._insert_position(conn, yesterday, high_f=60.0, entry_price=0.40)

        # Deduct from bankroll as if position was opened
        conn.execute("UPDATE portfolio SET bankroll = bankroll - 40 WHERE id=1")
        conn.commit()

        before_bankroll = float(
            conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"]
        )

        with patch("clients.nws_settlement.fetch_settlement") as mock_fetch:
            mock_fetch.return_value = {"actual_high_f": 75.0, "station": "KLGA", "source": "iem"}
            open_positions = _load_open_positions(conn)
            settlement_results, _force_close = _settle_expired_positions(conn, open_positions)

        assert pos_id in settlement_results, "Settlement returned no result for expired position"
        assert settlement_results[pos_id]["won"] is True

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        open_positions = _load_open_positions(conn)
        brain.run_cycle([], [], open_positions=open_positions,
                        settlement_results=settlement_results)

        row = conn.execute("SELECT status, realized_pnl FROM positions WHERE id=?",
                           (pos_id,)).fetchone()
        assert row["status"] == "WON", f"Expected WON, got {row['status']}"
        assert float(row["realized_pnl"]) > 0, "WON position should have positive PnL"

        after_bankroll = float(
            conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()["bankroll"]
        )
        assert after_bankroll > before_bankroll, "Bankroll should increase after WON settlement"

    def test_expired_lost_position_settles_to_lost(self, tmp_path):
        """Expired position with actual temp below threshold settles to LOST."""
        from datetime import date, timedelta
        from unittest.mock import patch
        from main import _settle_expired_positions, _load_open_positions
        from execution.exchange_executor import PaperExecutor

        yesterday = (date.today() - timedelta(days=1)).isoformat()
        conn = init_db(tmp_path / "settle_lost.db")
        pos_id = self._insert_position(conn, yesterday, high_f=80.0, entry_price=0.60, size_usd=60.0)

        with patch("clients.nws_settlement.fetch_settlement") as mock_fetch:
            mock_fetch.return_value = {"actual_high_f": 55.0, "station": "KLGA", "source": "iem"}
            open_positions = _load_open_positions(conn)
            settlement_results, _force_close = _settle_expired_positions(conn, open_positions)

        assert pos_id in settlement_results
        assert settlement_results[pos_id]["won"] is False

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        open_positions = _load_open_positions(conn)
        brain.run_cycle([], [], open_positions=open_positions,
                        settlement_results=settlement_results)

        row = conn.execute("SELECT status, realized_pnl FROM positions WHERE id=?",
                           (pos_id,)).fetchone()
        assert row["status"] == "LOST", f"Expected LOST, got {row['status']}"
        assert float(row["realized_pnl"]) < 0, "LOST position should have negative PnL"

    def test_future_position_not_settled(self, tmp_path):
        """Position with future target_date must NOT be settled."""
        from datetime import date, timedelta
        from unittest.mock import patch
        from main import _settle_expired_positions, _load_open_positions

        future = (date.today() + timedelta(days=3)).isoformat()
        conn = init_db(tmp_path / "settle_future.db")
        pos_id = self._insert_position(conn, future, high_f=70.0)

        with patch("clients.nws_settlement.fetch_settlement") as mock_fetch:
            open_positions = _load_open_positions(conn)
            settlement_results, _force_close = _settle_expired_positions(conn, open_positions)

        assert pos_id not in settlement_results, "Future position must not be settled"
        mock_fetch.assert_not_called()

    def test_markets_fetched_in_summary(self, tmp_path):
        """run_once summary must include markets_fetched and forecasts_fetched keys."""
        from unittest.mock import patch
        from main import run_once

        # Pass a fresh temp conn so the test never touches the real paper_bot.db.
        # Without a conn, run_once opens PAPER_DB_PATH and any lifecycle checks
        # against existing positions in that DB can have side-effects (e.g.
        # stale-forecast exits) that contaminate production data.
        conn = init_db(tmp_path / "summary_test.db")
        with patch("main._fetch_markets", return_value=[]) as _fm, \
             patch("main._fetch_forecasts", return_value=[]) as _ff:
            summary = run_once(paper=True, cycle_number=99997, conn=conn)

        assert "markets_fetched" in summary, "markets_fetched missing from summary"
        assert "forecasts_fetched" in summary, "forecasts_fetched missing from summary"
        assert isinstance(summary["markets_fetched"], int)
        assert isinstance(summary["forecasts_fetched"], int)
