"""
Phase 5a — Regression tests for known bugs.

Each test maps to a specific bug that caused or nearly caused real money loss.
If any of these tests fail, the bot has regressed to a known-broken state.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import pytest

from shared.params import Params
from shared.types import ModelForecast
from strategies.value_entry import ValueEntryStrategy
from core.forecaster import compute_fair_value
from state.db import init_db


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


def _forecast(city="NYC", target_date=None, predicted_high_f=75.0, model_name="GFS") -> ModelForecast:
    if target_date is None:
        target_date = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    return ModelForecast(
        model_name=model_name,
        city=city,
        target_date=target_date,
        predicted_high_f=predicted_high_f,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _future_date(days=5) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


# ─────────────────────────────────────────────────────────────────────────────
# Bug: current_price=0.0 is valid (not falsy)
# ─────────────────────────────────────────────────────────────────────────────

class TestCurrentPriceZeroIsValid:
    def test_current_price_zero_is_not_treated_as_missing(self, tmp_path):
        """A market price of 0.0 (prob=0%) is valid and should not be skipped."""
        conn = init_db(tmp_path / "t.db")
        date = _future_date(5)
        f = _forecast(city="NYC", target_date=date, predicted_high_f=90.0)
        market = {
            "id": "T1",
            "ticker": "T1",
            "city": "NYC",
            "target_date": date,
            "market_price": 0.0,  # valid: 0% probability
            "high_f": 75.0,
            "low_f": None,
            "market_type": "above",
            "open_interest": 100,
            "spread": None,
            "exchange": "kalshi",
            "target_size_usd": 100.0,
        }
        params = _params()
        strategy = ValueEntryStrategy()
        # Should not crash; market_price=0.0 is valid
        signals = strategy.generate_signals([market], [f], params=params, conn=conn)
        # Just verify no crash; the signal may or may not be generated depending on edge


# ─────────────────────────────────────────────────────────────────────────────
# Bug: Celsius double-conversion
# ─────────────────────────────────────────────────────────────────────────────

class TestCelsiusDoubleConversion:
    def test_fair_value_consistent_for_same_inputs(self):
        """Calling compute_fair_value twice with same inputs returns same result.

        Regression: a Celsius conversion bug caused the forecast temp to be
        modified in-place, so the second call got a lower (already-converted) value.
        """
        date = _future_date(5)
        f = _forecast(city="NYC", target_date=date, predicted_high_f=25.0)  # 25°C = 77°F
        params = _params()

        result1 = compute_fair_value([f], "NYC", date, "above", 75.0, None, params, use_mc=False)
        result2 = compute_fair_value([f], "NYC", date, "above", 75.0, None, params, use_mc=False)

        assert result1[0] == result2[0], "compute_fair_value is not idempotent — possible double-conversion"
        assert result1[1] == result2[1], "consensus changed between calls — mutation bug"


# ─────────────────────────────────────────────────────────────────────────────
# Bug: entry_price uses fill_price not signal price
# ─────────────────────────────────────────────────────────────────────────────

class TestEntryPriceIsFillPrice:
    def test_entry_price_differs_from_executable_price(self, tmp_path):
        """Positions must use fill_price (with slippage), not the signal's executable_price.

        Regression: early code stored sig.executable_price as entry_price,
        making PnL calculations appear more favorable than reality.
        """
        import random
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor
        from strategies.base import Signal

        conn = init_db(tmp_path / "t.db")
        conn.execute(
            "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
            "VALUES ('T1','T1','NYC','2026-06-15','above','kalshi')"
        )
        conn.commit()

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        sig = Signal(
            strategy_name="value_entry",
            market_id="T1",
            ticker="T1",
            source="kalshi",
            city="NYC",
            target_date="2026-06-15",
            market_type="above",
            high_f=75.0,
            market_price=0.30,
            fair_value=0.20,
            executable_price=0.32,
            edge=0.10,
            executable_edge=0.18,
            effective_prob=0.80,
            effective_price=0.32,
            effective_edge=0.18,
            confidence=0.8,
            consensus_f=68.0,
            agreement=2.0,
            n_models=3,
            side="NO",
            execution_depth_usd=200.0,
        )

        brain._execute_order({"signal": sig, "size_usd": 50.0})

        row = conn.execute("SELECT entry_price FROM positions LIMIT 1").fetchone()
        if row:
            # fill_price = executable_price + max(0.01, price * 0.01) slippage
            price = sig.executable_price
            slippage = max(0.01, price * 0.01)
            fill_price = min(0.99, price + slippage)
            assert row["entry_price"] == pytest.approx(fill_price, abs=0.001), \
                f"entry_price={row['entry_price']} != fill_price={fill_price}"


# ─────────────────────────────────────────────────────────────────────────────
# Bug: cash_available = bankroll (bankroll already tracks deductions)
# ─────────────────────────────────────────────────────────────────────────────

class TestCashAvailableEqualsBankroll:
    def test_cash_available_equals_bankroll_initially(self, tmp_path):
        """On init, cash_available must equal bankroll."""
        conn = init_db(tmp_path / "t.db")
        row = conn.execute("SELECT bankroll, cash_available FROM portfolio WHERE id=1").fetchone()
        assert row is not None
        assert row["cash_available"] == pytest.approx(row["bankroll"], abs=0.01)

    def test_cash_available_equals_bankroll_after_order(self, tmp_path):
        """After executing an order, cash_available must still equal bankroll."""
        import random
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor
        from strategies.base import Signal

        conn = init_db(tmp_path / "t.db")
        conn.execute(
            "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
            "VALUES ('T1','T1','NYC','2026-06-15','above','kalshi')"
        )
        conn.commit()

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        sig = Signal(
            strategy_name="value_entry",
            market_id="T1", ticker="T1", source="kalshi",
            city="NYC", target_date="2026-06-15", market_type="above",
            high_f=75.0, market_price=0.30, fair_value=0.20,
            executable_price=0.32, edge=0.10, executable_edge=0.18,
            effective_prob=0.80, effective_price=0.32, effective_edge=0.18,
            confidence=0.8, consensus_f=68.0, agreement=2.0, n_models=3,
            side="NO", execution_depth_usd=200.0,
        )

        random.seed(1)
        brain._execute_order({"signal": sig, "size_usd": 50.0})

        row = conn.execute("SELECT bankroll, cash_available FROM portfolio WHERE id=1").fetchone()
        assert row["cash_available"] == pytest.approx(row["bankroll"], abs=0.01)


# ─────────────────────────────────────────────────────────────────────────────
# Bug: Position status is 'OPENED' not 'OPEN'
# ─────────────────────────────────────────────────────────────────────────────

class TestPositionStatusIsOPENED:
    def test_new_positions_have_OPENED_status(self, tmp_path):
        """Positions must be created with status='OPENED', not 'OPEN'."""
        import random
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor
        from strategies.base import Signal

        conn = init_db(tmp_path / "t.db")
        conn.execute(
            "INSERT OR IGNORE INTO markets (id, ticker, city, target_date, market_type, exchange) "
            "VALUES ('T1','T1','NYC','2026-06-15','above','kalshi')"
        )
        conn.commit()

        brain = Brain(conn=conn, params=_params(), dry_run=False, executor=PaperExecutor())
        sig = Signal(
            strategy_name="value_entry",
            market_id="T1", ticker="T1", source="kalshi",
            city="NYC", target_date="2026-06-15", market_type="above",
            high_f=75.0, market_price=0.30, fair_value=0.20,
            executable_price=0.32, edge=0.10, executable_edge=0.18,
            effective_prob=0.80, effective_price=0.32, effective_edge=0.18,
            confidence=0.8, consensus_f=68.0, agreement=2.0, n_models=3,
            side="NO", execution_depth_usd=200.0,
        )

        random.seed(1)
        brain._execute_order({"signal": sig, "size_usd": 50.0})

        rows = conn.execute("SELECT status FROM positions").fetchall()
        for row in rows:
            assert row["status"] == "OPENED", \
                f"Position has status='{row['status']}' but expected 'OPENED'"

    def test_open_position_query_uses_OPENED(self, tmp_path):
        """Queries for open positions must use 'OPENED' not 'OPEN'."""
        conn = init_db(tmp_path / "t.db")
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO positions (ticker, city, target_date, market_type, side, "
            "entry_price, size_usd, status, strategy_name, opened_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("T1", "NYC", "2026-06-15", "above", "NO", 0.30, 30.0, "OPENED", "value_entry", now),
        )
        conn.commit()

        # The standard query pattern uses NOT IN (terminal states)
        rows = conn.execute(
            "SELECT * FROM positions WHERE status NOT IN "
            "('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"
        ).fetchall()
        assert len(rows) == 1, "Position with 'OPENED' status should appear in open positions query"

        # A query using 'OPEN' (wrong) would return nothing
        rows_wrong = conn.execute(
            "SELECT * FROM positions WHERE status = 'OPEN'"
        ).fetchall()
        assert len(rows_wrong) == 0, "There should be no positions with status='OPEN'"


# ─────────────────────────────────────────────────────────────────────────────
# Bug: Forecast dedup doesn't crash on duplicate insert
# ─────────────────────────────────────────────────────────────────────────────

class TestForecastDedupNoCrash:
    def test_duplicate_forecast_insert_does_not_crash(self, tmp_path):
        """The forecasts table has a UNIQUE constraint on (model_name, city, target_date, run_id).

        A duplicate insert should silently succeed (INSERT OR IGNORE) without raising.
        """
        conn = init_db(tmp_path / "t.db")
        run_id = "2026033100"
        # First insert
        conn.execute(
            "INSERT OR IGNORE INTO forecasts "
            "(model_name, city, target_date, run_id, predicted_high_f, fetched_at) "
            "VALUES (?,?,?,?,?,?)",
            ("GFS", "NYC", "2026-06-15", run_id, 75.0, datetime.now(timezone.utc).isoformat()),
        )
        # Second insert — same key → should NOT raise
        try:
            conn.execute(
                "INSERT OR IGNORE INTO forecasts "
                "(model_name, city, target_date, run_id, predicted_high_f, fetched_at) "
                "VALUES (?,?,?,?,?,?)",
                ("GFS", "NYC", "2026-06-15", run_id, 76.0, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        except Exception as e:
            pytest.fail(f"Duplicate forecast insert raised exception: {e}")

        count = conn.execute("SELECT COUNT(*) AS c FROM forecasts").fetchone()["c"]
        assert count == 1, "Duplicate insert should have been ignored, not added"


# ─────────────────────────────────────────────────────────────────────────────
# Bug: compute_fair_value returns (None, ...) for missing city — callers must check
# ─────────────────────────────────────────────────────────────────────────────

class TestFairValueNoneHandling:
    def test_none_fair_value_for_missing_forecast(self):
        """When no forecast exists, fair_value is None — callers must not trade."""
        params = _params()
        fair, _, _, n = compute_fair_value(
            [], "NYC", _future_date(5), "above", 75.0, None, params
        )
        assert fair is None
        assert n == 0

    def test_value_entry_skips_when_fair_value_none(self):
        """ValueEntryStrategy must skip markets with no forecast."""
        date = _future_date(5)
        market = {
            "id": "T1", "ticker": "T1", "city": "NYC",
            "target_date": date, "market_price": 0.30,
            "high_f": 75.0, "low_f": None, "market_type": "above",
            "open_interest": 100, "spread": None, "exchange": "kalshi",
            "target_size_usd": 100.0,
        }
        # No forecasts provided at all
        signals = ValueEntryStrategy().generate_signals([market], [], params=_params())
        assert len(signals) == 0


# ─────────────────────────────────────────────────────────────────────────────
# Bug: probabilities must always be in [0.01, 0.99]
# ─────────────────────────────────────────────────────────────────────────────

class TestProbabilityBounds:
    def test_fair_value_never_outside_bounds(self):
        """compute_fair_value should always return fair_value in [0.01, 0.99]."""
        date = _future_date(5)
        params = _params(base_std_f=1.0, use_empirical_ensemble=False)
        for temp in [0.0, 50.0, 75.0, 100.0, 150.0, -50.0]:
            f = _forecast(city="NYC", target_date=date, predicted_high_f=temp)
            fair, _, _, n = compute_fair_value(
                [f], "NYC", date, "above", 75.0, None, params, use_mc=False
            )
            if fair is not None:
                assert 0.01 <= fair <= 0.99, \
                    f"predicted_high_f={temp} → fair_value={fair} out of bounds"

    def test_probability_bounds_for_band_market(self):
        date = _future_date(5)
        params = _params(use_empirical_ensemble=False)
        for temp in [40.0, 60.0, 75.0, 85.0, 100.0]:
            f = _forecast(city="NYC", target_date=date, predicted_high_f=temp)
            fair, _, _, _ = compute_fair_value(
                [f], "NYC", date, "band", 78.0, 72.0, params, use_mc=False
            )
            if fair is not None:
                assert 0.01 <= fair <= 0.99
