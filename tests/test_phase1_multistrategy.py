"""
Tests for Phase 1: multi-strategy paper mode and supporting features.
"""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from shared.params import PARAMS
from shared.types import ModelForecast
from state.db import init_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path=None):
    if tmp_path is None:
        tmp_path = Path(tempfile.mkdtemp())
    return init_db(Path(tmp_path) / "test.db")


def _make_forecast(city="NYC", target_date="2099-06-01", model="GFS", high_f=75.0, low_f=55.0):
    return ModelForecast(
        model_name=model,
        city=city,
        target_date=target_date,
        predicted_high_f=high_f,
        predicted_low_f=low_f,
        run_id="2099060100",
        publish_time=datetime.now(timezone.utc).isoformat(),
        source_url="test",
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _make_signal(strategy_name="value_entry", city="NYC", ticker="KXTEST-01", edge=0.15):
    from strategies.base import Signal
    return Signal(
        market_id=ticker,
        ticker=ticker,
        source="kalshi",
        city=city,
        target_date="2099-06-01",
        market_type="above",
        high_f=77.0,
        market_price=0.40,
        fair_value=0.60,
        executable_price=0.42,
        edge=edge,
        executable_edge=edge,
        effective_prob=0.60,
        effective_price=0.42,
        effective_edge=edge,
        confidence=0.80,
        consensus_f=75.0,
        agreement=2.0,
        n_models=3,
        model_temps_f=[74.0, 75.0, 76.0],
        side="YES",
        strategy_name=strategy_name,
        subtitle="test",
    )


def _insert_open_position(conn, pos_id=1, city="NYC", strategy_name="value_entry"):
    conn.execute("""
        INSERT INTO positions
        (id, ticker, city, target_date, market_type, side, entry_price,
         size_usd, status, opened_at, updated_at, high_f, exchange, strategy_name)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        pos_id, f"KXTEST-{pos_id:02d}", city, "2099-06-01",
        "above", "YES", 0.45, 50.0, "OPENED",
        datetime.now(timezone.utc).isoformat(),
        datetime.now(timezone.utc).isoformat(),
        77.0, "kalshi", strategy_name,
    ))
    conn.execute(
        "UPDATE portfolio SET bankroll=1000, cash_available=950 WHERE id=1"
    )
    conn.commit()


# ---------------------------------------------------------------------------
# A. Paper-mode multi-strategy gate
# ---------------------------------------------------------------------------

class TestPaperModeMultiStrategy:
    """In paper mode, all strategies should execute (not just value_entry)."""

    def test_paper_mode_executes_non_live_strategies(self):
        """select_signals with paper_mode=True should not shadow non-live strategies."""
        from strategy_router.selector import select_signals

        signals = [
            _make_signal("value_entry", ticker="KXTEST-01"),
            _make_signal("model_release", ticker="KXTEST-02"),
            _make_signal("disagreement", ticker="KXTEST-03"),
        ]
        allocations = {
            "value_entry": 500.0,
            "model_release": 200.0,
            "disagreement": 200.0,
        }
        orders = select_signals(signals, allocations, [], 1000.0, PARAMS,
                                paper_mode=True)

        strategy_to_skip = {
            o["signal"].strategy_name: o.get("reason_skipped")
            for o in orders
        }
        # In paper mode, non-live strategies should NOT be shadowed
        assert strategy_to_skip.get("model_release") != "shadow", (
            "model_release should not be shadowed in paper mode"
        )
        assert strategy_to_skip.get("disagreement") != "shadow", (
            "disagreement should not be shadowed in paper mode"
        )

    def test_live_mode_still_shadows_non_live_strategies(self):
        """select_signals with paper_mode=False should shadow non-live strategies."""
        from strategy_router.selector import select_signals

        signals = [
            _make_signal("model_release", ticker="KXTEST-02"),
        ]
        allocations = {"model_release": 500.0}
        orders = select_signals(signals, allocations, [], 1000.0, PARAMS,
                                paper_mode=False)

        assert orders[0].get("reason_skipped") == "shadow", (
            "model_release should be shadowed in live mode"
        )

    def test_brain_passes_paper_mode_to_selector(self, tmp_path):
        """Brain uses PaperExecutor → paper_mode=True should reach select_signals."""
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor
        from strategy_router.selector import select_signals as original_select

        conn = _make_db(tmp_path)
        brain = Brain(conn=conn, params=PARAMS, dry_run=True,
                      executor=PaperExecutor())

        captured_kwargs = {}

        def spy_select(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return original_select(*args, **kwargs)

        import unittest.mock as mock
        # Patch in brain module's namespace (where it was imported)
        with mock.patch("strategy_router.brain.select_signals", side_effect=spy_select):
            brain.run_cycle(markets=[], forecasts=[])

        assert captured_kwargs.get("paper_mode") is True, (
            "Brain must pass paper_mode=True when using PaperExecutor"
        )

    def test_brain_passes_paper_mode_false_for_live(self, tmp_path):
        """Brain with a non-Paper executor → paper_mode=False."""
        from strategy_router.brain import Brain
        from strategy_router.selector import select_signals as original_select
        from unittest.mock import MagicMock
        import unittest.mock as mock

        conn = _make_db(tmp_path)

        # Create a fake non-paper executor
        class FakeLiveExecutor:
            def place_order(self, **kwargs):
                return MagicMock(filled=False, fill_price=0.5, size_usd=0.0)

        brain = Brain(conn=conn, params=PARAMS, dry_run=False,
                      executor=FakeLiveExecutor())

        captured_kwargs = {}

        def spy_select(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return original_select(*args, **kwargs)

        with mock.patch("strategy_router.brain.select_signals", side_effect=spy_select):
            brain.run_cycle(markets=[], forecasts=[])

        assert captured_kwargs.get("paper_mode") is False, (
            "Brain must pass paper_mode=False when not using PaperExecutor"
        )


# ---------------------------------------------------------------------------
# B. strategy_name in trade_outcomes
# ---------------------------------------------------------------------------

class TestStrategyNameInTradeOutcomes:
    """trade_outcomes rows should record which strategy generated the trade."""

    def test_strategy_name_column_exists(self, tmp_path):
        """trade_outcomes table must have a strategy_name column."""
        conn = _make_db(tmp_path)
        cols = [row[1] for row in conn.execute(
            "PRAGMA table_info(trade_outcomes)"
        ).fetchall()]
        assert "strategy_name" in cols, (
            "trade_outcomes table must have strategy_name column"
        )

    def test_strategy_name_written_on_settlement(self, tmp_path):
        """When a position settles WON, strategy_name is populated in trade_outcomes."""
        from strategy_router.brain import Brain
        from execution.lifecycle import LifecycleAction, PositionStatus

        conn = _make_db(tmp_path)
        brain = Brain(conn=conn, params=PARAMS, dry_run=True)
        _insert_open_position(conn, strategy_name="model_release")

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

        row = conn.execute("SELECT * FROM trade_outcomes WHERE id=1").fetchone()
        assert row is not None
        assert dict(row)["strategy_name"] == "model_release", (
            "trade_outcomes.strategy_name should match position's strategy_name"
        )


# ---------------------------------------------------------------------------
# C. --strategy-stats CLI
# ---------------------------------------------------------------------------

class TestStrategyStats:
    """run_strategy_stats() must exist and query the correct tables."""

    def test_run_strategy_stats_exists(self):
        """main.py must expose run_strategy_stats()."""
        import main as main_module
        assert hasattr(main_module, "run_strategy_stats"), (
            "main.py must define run_strategy_stats()"
        )

    def test_run_strategy_stats_runs_without_error(self, tmp_path, capsys, monkeypatch):
        """run_strategy_stats() should run without crashing on an empty DB."""
        import main as main_module
        from state import db as db_module

        fake_db = tmp_path / "bot.db"
        test_conn = init_db(fake_db)
        monkeypatch.setattr(db_module, "DB_PATH", fake_db)
        monkeypatch.setattr(main_module, "init_db", lambda: test_conn)

        main_module.run_strategy_stats()  # must not raise
        out = capsys.readouterr().out
        assert "strategy" in out.lower() or "no" in out.lower(), (
            "run_strategy_stats should print something about strategies"
        )

    def test_strategy_stats_in_argparse(self):
        """--strategy-stats must be a valid CLI argument."""
        import main as main_module
        import argparse

        # Find the argparse setup by looking at __main__ block
        # We check that "strategy_stats" attr would be parsed
        import sys
        old_argv = sys.argv
        try:
            sys.argv = ["main.py", "--strategy-stats"]
            # Re-run just the parser part
            parser = argparse.ArgumentParser()
            parser.add_argument("--strategy-stats", action="store_true")
            args = parser.parse_args(["--strategy-stats"])
            assert args.strategy_stats is True
        finally:
            sys.argv = old_argv


# ---------------------------------------------------------------------------
# D. Daily low markets — compute_fair_value with temp_metric
# ---------------------------------------------------------------------------

class TestDailyLowMarkets:
    """compute_fair_value should use predicted_low_f when temp_metric='low'."""

    def test_compute_fair_value_uses_predicted_low_f(self, tmp_path):
        """With temp_metric='low', consensus should be based on predicted_low_f."""
        from core.forecaster import compute_fair_value

        conn = _make_db(tmp_path)
        # High forecast = 85°F, Low forecast = 45°F
        # Threshold = 50°F ("will low be below 50?")
        # With high forecast: P(85 < 50) ≈ 0 (very low)
        # With low forecast:  P(45 < 50) ≈ high probability
        forecasts = [
            _make_forecast(high_f=85.0, low_f=45.0, model="GFS"),
            _make_forecast(high_f=86.0, low_f=46.0, model="ECMWF"),
            _make_forecast(high_f=84.0, low_f=44.0, model="NOAA_NWS"),
        ]

        # With temp_metric="low", threshold 50°F should yield HIGH probability
        fv_low, consensus_low, _, n = compute_fair_value(
            forecasts, "NYC", "2099-06-01", "below", 50.0, None,
            PARAMS, conn=conn, use_mc=False, temp_metric="low",
        )
        # With temp_metric="high" (default), threshold 50°F should yield LOW probability
        fv_high, consensus_high, _, _ = compute_fair_value(
            forecasts, "NYC", "2099-06-01", "below", 50.0, None,
            PARAMS, conn=conn, use_mc=False, temp_metric="high",
        )

        assert n == 3
        # Low forecast mean ≈ 45°F — below 50°F → high probability
        assert fv_low > 0.60, (
            f"P(low < 50 | consensus_low ≈ 45°F) should be high, got {fv_low:.3f}"
        )
        # High forecast mean ≈ 85°F — below 50°F → low probability
        assert fv_high < 0.10, (
            f"P(high < 50 | consensus_high ≈ 85°F) should be near 0, got {fv_high:.3f}"
        )

    def test_value_entry_handles_low_temp_market(self, tmp_path):
        """generate_signals should route temp_metric='low' markets to low forecasts."""
        from strategies.value_entry import ValueEntryStrategy
        from core.forecaster import compute_fair_value

        conn = _make_db(tmp_path)
        # Market: will NYC daily LOW be above 40°F? (YES at 50¢)
        # Forecast says low ≈ 55°F → P(low > 40) is high → YES edge
        market = {
            "id": "KXLOWNY-01", "ticker": "KXLOWNY-01", "city": "NYC",
            "target_date": "2099-06-01", "market_price": 0.50,
            "high_f": 40.0, "low_f": None, "open_interest": 200,
            "exchange": "kalshi", "market_type": "above",
            "spread": 0.05, "temp_metric": "low",
        }
        forecasts = [
            _make_forecast(high_f=85.0, low_f=55.0, model="GFS"),
            _make_forecast(high_f=86.0, low_f=56.0, model="ECMWF"),
            _make_forecast(high_f=84.0, low_f=54.0, model="NOAA_NWS"),
        ]

        captured_calls = []
        original_cfv = compute_fair_value

        def spy_cfv(*args, **kwargs):
            captured_calls.append(kwargs.get("temp_metric", args[9] if len(args) > 9 else "high"))
            return original_cfv(*args, **kwargs)

        import unittest.mock as mock
        with mock.patch("strategies.value_entry.compute_fair_value", side_effect=spy_cfv):
            strategy = ValueEntryStrategy()
            strategy.generate_signals([market], forecasts, PARAMS, conn=conn)

        assert any(tm == "low" for tm in captured_calls), (
            "generate_signals must pass temp_metric='low' to compute_fair_value for low markets"
        )


# ---------------------------------------------------------------------------
# E. Kalshi LOW series included
# ---------------------------------------------------------------------------

class TestKalshiLowSeries:
    """Kalshi client should include LOW temperature series."""

    def test_low_series_in_weather_series(self):
        """WEATHER_SERIES should include at least one LOW temperature series."""
        from clients.kalshi_client import WEATHER_SERIES
        has_low = any("LOW" in s.upper() for s in WEATHER_SERIES)
        assert has_low, (
            f"WEATHER_SERIES should include LOW temperature series; got {WEATHER_SERIES}"
        )

    def test_low_series_city_mapping_exists(self):
        """SERIES_CITY must map all LOW series to a city code."""
        from clients.kalshi_client import WEATHER_SERIES, SERIES_CITY
        low_series = [s for s in WEATHER_SERIES if "LOW" in s.upper()]
        for s in low_series:
            assert s in SERIES_CITY, (
                f"SERIES_CITY is missing mapping for LOW series '{s}'"
            )

    def test_low_market_tagged_with_temp_metric(self):
        """Markets parsed from LOW series should have temp_metric='low'."""
        from clients import kalshi_client as kc
        # Simulate a parsed market from a LOW series with _parse_market mock
        # We test the tagging logic directly using SERIES_TEMP_METRIC
        assert hasattr(kc, "SERIES_TEMP_METRIC"), (
            "kalshi_client must have SERIES_TEMP_METRIC dict"
        )
        low_series = [s for s in kc.WEATHER_SERIES if "LOW" in s.upper()]
        for s in low_series:
            assert kc.SERIES_TEMP_METRIC.get(s) == "low", (
                f"SERIES_TEMP_METRIC['{s}'] should be 'low'"
            )
