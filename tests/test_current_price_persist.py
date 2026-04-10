"""
Tests for FIX 1: current_price persisted to DB in Step 1b.
Tests for FIX 2: sparse forecast coverage guard suppresses stale exits.
Tests for FIX 3A: run_cleanup marks zombie positions.
Tests for FIX 3B: zero-size order guard already exists in _execute_order.
"""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from tests.helpers.factories import make_db, make_position


def _fresh_ts(offset_hours: float = 0.0) -> str:
    from datetime import timedelta
    return (datetime.now(timezone.utc) - timedelta(hours=offset_hours)).isoformat()


# ---------------------------------------------------------------------------
# FIX 1: current_price persisted to DB during Step 1b
# ---------------------------------------------------------------------------

class TestCurrentPricePersist:

    def test_current_price_written_to_db(self, tmp_path):
        """After run_cycle with a market, current_price should be updated in DB."""
        from state.db import init_db
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor

        conn = init_db(tmp_path / "test.db")
        conn.execute("PRAGMA foreign_keys = OFF")

        # Insert an open position with NULL current_price
        conn.execute(
            """INSERT INTO positions
               (strategy_name, ticker, city, target_date, side, entry_price,
                size_usd, status, opened_at)
               VALUES ('v','TICKER-A','NYC','2026-06-01','YES',0.45,100.0,'HOLDING',?)""",
            (_fresh_ts(2.0),)
        )
        conn.commit()
        pos_id = conn.execute("SELECT id FROM positions").fetchone()[0]

        # Verify current_price is NULL before run_cycle
        row = conn.execute("SELECT current_price FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert row[0] is None, "current_price should be NULL before cycle"

        # Create a market with a matching ticker and market_price=0.55
        markets = [{"ticker": "TICKER-A", "market_price": 0.55, "city": "NYC",
                    "target_date": "2026-06-01", "market_type": "above", "high_f": 75.0,
                    "exchange": "polymarket", "id": "m1"}]

        health_path = tmp_path / "health.json"
        brain = Brain(conn=conn, executor=PaperExecutor(), health_path=health_path, dry_run=True)

        open_positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]

        with patch("strategy_router.brain.write_heartbeat"), \
             patch("strategy_router.brain.archive_old_positions"), \
             patch("strategy_router.brain.archive_old_forecasts"), \
             patch("strategy_router.brain.vacuum_if_needed"), \
             patch("strategy_router.brain.run_regret_analysis"), \
             patch("strategy_router.brain.run_counterfactual_analysis"), \
             patch("strategy_router.brain.compute_city_performance"), \
             patch("strategy_router.brain.check_strategy_promotion"):
            brain.run_cycle(markets, [], open_positions=open_positions)

        # Verify current_price is now 0.55 in DB
        row = conn.execute("SELECT current_price FROM positions WHERE id=?", (pos_id,)).fetchone()
        assert row[0] is not None, "current_price should not be NULL after cycle"
        assert abs(float(row[0]) - 0.55) < 0.001, f"Expected 0.55, got {row[0]}"

    def test_current_price_not_updated_when_no_matching_market(self, tmp_path):
        """If no market matches the position ticker, current_price stays unchanged."""
        from state.db import init_db
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor

        conn = init_db(tmp_path / "test.db")
        conn.execute("PRAGMA foreign_keys = OFF")

        conn.execute(
            """INSERT INTO positions
               (strategy_name, ticker, city, target_date, side, entry_price,
                size_usd, status, opened_at, current_price)
               VALUES ('v','TICKER-X','NYC','2026-06-01','YES',0.45,100.0,'HOLDING',?,0.40)""",
            (_fresh_ts(2.0),)
        )
        conn.commit()
        pos_id = conn.execute("SELECT id FROM positions").fetchone()[0]

        # Market with a DIFFERENT ticker
        markets = [{"ticker": "DIFFERENT-TICKER", "market_price": 0.80, "city": "NYC",
                    "target_date": "2026-06-01", "market_type": "above", "high_f": 75.0,
                    "exchange": "polymarket", "id": "m1"}]

        health_path = tmp_path / "health.json"
        brain = Brain(conn=conn, executor=PaperExecutor(), health_path=health_path, dry_run=True)
        open_positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]

        with patch("strategy_router.brain.write_heartbeat"), \
             patch("strategy_router.brain.archive_old_positions"), \
             patch("strategy_router.brain.archive_old_forecasts"), \
             patch("strategy_router.brain.vacuum_if_needed"), \
             patch("strategy_router.brain.run_regret_analysis"), \
             patch("strategy_router.brain.run_counterfactual_analysis"), \
             patch("strategy_router.brain.compute_city_performance"), \
             patch("strategy_router.brain.check_strategy_promotion"):
            brain.run_cycle(markets, [], open_positions=open_positions)

        row = conn.execute("SELECT current_price FROM positions WHERE id=?", (pos_id,)).fetchone()
        # Should remain at 0.40 (not updated to 0.80)
        assert abs(float(row[0]) - 0.40) < 0.001, f"Expected 0.40 (unchanged), got {row[0]}"


# ---------------------------------------------------------------------------
# FIX 2: Sparse forecast coverage guard
# ---------------------------------------------------------------------------

class TestSparseForecastGuard:

    def test_sparse_forecasts_suppresses_stale_exit(self, tmp_path):
        """5 open positions + only 1 forecast → skip_stale_exit should be True."""
        from state.db import init_db
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor
        from execution.lifecycle import run_lifecycle_cycle
        from shared.types import ModelForecast

        conn = init_db(tmp_path / "test.db")
        conn.execute("PRAGMA foreign_keys = OFF")

        # Insert 5 HOLDING positions with stale-looking state
        for i in range(5):
            conn.execute(
                """INSERT INTO positions
                   (strategy_name, ticker, city, target_date, side, entry_price,
                    size_usd, status, opened_at)
                   VALUES (?,?,?,?,?,?,?,'HOLDING',?)""",
                (f"v", f"T{i}", "NYC", "2026-06-30", "YES", 0.45, 100.0, _fresh_ts(100.0))
            )
        conn.commit()

        # Only 1 forecast for 1 of 5 positions — sparse coverage
        now_iso = _fresh_ts()
        from shared.types import ModelForecast
        one_forecast = ModelForecast(
            city="NYC", target_date="2026-06-30",
            model_name="GFS", predicted_high_f=70.0,
            run_id="test", source_url="x", fetched_at=now_iso
        )

        open_positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        assert len(open_positions) == 5

        # Capture what skip_stale_exit value is passed to run_lifecycle_cycle
        captured = {}
        orig_run = run_lifecycle_cycle

        def mock_lifecycle(positions, forecasts, settlement_results=None, params=None,
                           conn=None, skip_stale_exit=False):
            captured["skip_stale_exit"] = skip_stale_exit
            return orig_run(positions, forecasts, settlement_results, params, conn, skip_stale_exit)

        health_path = tmp_path / "health.json"
        brain = Brain(conn=conn, executor=PaperExecutor(), health_path=health_path, dry_run=True)

        with patch("strategy_router.brain.write_heartbeat"), \
             patch("strategy_router.brain.archive_old_positions"), \
             patch("strategy_router.brain.archive_old_forecasts"), \
             patch("strategy_router.brain.vacuum_if_needed"), \
             patch("strategy_router.brain.run_regret_analysis"), \
             patch("strategy_router.brain.run_counterfactual_analysis"), \
             patch("strategy_router.brain.compute_city_performance"), \
             patch("strategy_router.brain.check_strategy_promotion"), \
             patch("strategy_router.brain.run_lifecycle_cycle", side_effect=mock_lifecycle):
            brain.run_cycle([], [one_forecast], open_positions=open_positions)

        assert "skip_stale_exit" in captured, "run_lifecycle_cycle was not called"
        assert captured["skip_stale_exit"] is True, (
            f"Expected skip_stale_exit=True for sparse coverage (1 forecast / 5 positions), "
            f"got {captured['skip_stale_exit']}"
        )

    def test_full_coverage_does_not_suppress(self, tmp_path):
        """Full forecast coverage should NOT suppress stale exits."""
        from state.db import init_db
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor
        from execution.lifecycle import run_lifecycle_cycle
        from shared.types import ModelForecast

        conn = init_db(tmp_path / "test.db")
        conn.execute("PRAGMA foreign_keys = OFF")

        conn.execute(
            """INSERT INTO positions
               (strategy_name, ticker, city, target_date, side, entry_price,
                size_usd, status, opened_at)
               VALUES ('v','T1','NYC','2026-06-30','YES',0.45,100.0,'HOLDING',?)""",
            (_fresh_ts(100.0),)
        )
        conn.commit()

        # 4 forecasts for 1 position — full coverage (400%)
        now_iso = _fresh_ts()
        forecasts = [
            ModelForecast(city="NYC", target_date="2026-06-30", model_name=m,
                          predicted_high_f=70.0, run_id="test", source_url="x", fetched_at=now_iso)
            for m in ["GFS", "ECMWF", "ICON", "CFS"]
        ]

        open_positions = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        captured = {}
        orig_run = run_lifecycle_cycle

        def mock_lifecycle(positions, forecasts, settlement_results=None, params=None,
                           conn=None, skip_stale_exit=False):
            captured["skip_stale_exit"] = skip_stale_exit
            return orig_run(positions, forecasts, settlement_results, params, conn, skip_stale_exit)

        health_path = tmp_path / "health.json"
        brain = Brain(conn=conn, executor=PaperExecutor(), health_path=health_path, dry_run=True)

        with patch("strategy_router.brain.write_heartbeat"), \
             patch("strategy_router.brain.archive_old_positions"), \
             patch("strategy_router.brain.archive_old_forecasts"), \
             patch("strategy_router.brain.vacuum_if_needed"), \
             patch("strategy_router.brain.run_regret_analysis"), \
             patch("strategy_router.brain.run_counterfactual_analysis"), \
             patch("strategy_router.brain.compute_city_performance"), \
             patch("strategy_router.brain.check_strategy_promotion"), \
             patch("strategy_router.brain.run_lifecycle_cycle", side_effect=mock_lifecycle):
            brain.run_cycle([], forecasts, open_positions=open_positions)

        assert captured.get("skip_stale_exit") is False, (
            "Full coverage should not suppress stale exits"
        )


# ---------------------------------------------------------------------------
# FIX 3A: run_cleanup marks zombie positions
# ---------------------------------------------------------------------------

class TestRunCleanup:

    def test_cleanup_marks_zero_size_positions(self, tmp_path):
        """run_cleanup should close positions with size_usd <= 0."""
        from state.db import init_db
        from main import run_cleanup

        conn = init_db(tmp_path / "test.db")
        conn.execute("PRAGMA foreign_keys = OFF")

        # Insert a zombie (size_usd=0) HOLDING position
        conn.execute(
            """INSERT INTO positions
               (strategy_name, ticker, city, target_date, side, entry_price,
                size_usd, status, opened_at)
               VALUES ('v','T1','NYC','2026-06-01','YES',0.45,0.0,'HOLDING',?)""",
            (_fresh_ts(5.0),)
        )
        # Insert a normal position — should NOT be touched
        conn.execute(
            """INSERT INTO positions
               (strategy_name, ticker, city, target_date, side, entry_price,
                size_usd, status, opened_at)
               VALUES ('v','T2','NYC','2026-06-02','YES',0.45,100.0,'HOLDING',?)""",
            (_fresh_ts(5.0),)
        )
        conn.commit()

        # Point cleanup at our test DB by monkey-patching PAPER_DB_PATH
        import main as main_mod
        orig_paper = main_mod.PAPER_DB_PATH
        orig_init = main_mod.init_db
        main_mod.PAPER_DB_PATH = tmp_path / "test.db"
        main_mod.init_db = lambda path=None: conn
        try:
            run_cleanup(paper=True)
        finally:
            main_mod.PAPER_DB_PATH = orig_paper
            main_mod.init_db = orig_init

        rows = conn.execute("SELECT id, size_usd, status FROM positions ORDER BY id").fetchall()
        assert rows[0]["status"] == "EXITED_STOP", "Zombie should be EXITED_STOP"
        assert rows[0]["size_usd"] == 0.0
        assert rows[1]["status"] == "HOLDING", "Normal position should remain HOLDING"

    def test_cleanup_syncs_cash_available(self, tmp_path):
        """run_cleanup should set cash_available = bankroll."""
        from state.db import init_db
        from main import run_cleanup

        conn = init_db(tmp_path / "test.db")
        conn.execute("PRAGMA foreign_keys = OFF")

        # Manually desync cash_available from bankroll
        conn.execute(
            "UPDATE portfolio SET bankroll=5000.0, cash_available=3000.0 WHERE id=1"
        )
        conn.commit()

        import main as main_mod
        orig_paper = main_mod.PAPER_DB_PATH
        orig_init = main_mod.init_db
        main_mod.PAPER_DB_PATH = tmp_path / "test.db"
        main_mod.init_db = lambda path=None: conn
        try:
            run_cleanup(paper=True)
        finally:
            main_mod.PAPER_DB_PATH = orig_paper
            main_mod.init_db = orig_init

        row = conn.execute("SELECT bankroll, cash_available FROM portfolio WHERE id=1").fetchone()
        assert abs(row["bankroll"] - row["cash_available"]) < 0.01, (
            f"cash_available ({row['cash_available']}) should equal bankroll ({row['bankroll']})"
        )
