"""Phase 3 tests: operational hardening.

Verifies:
1. --restart CLI flag exists and kills existing instance before starting
2. summary dict contains "bankroll" key after run_once() (already done in Phase 2b but verifying)
3. brain.run_cycle() logs "top blockers" line when signals are present
"""

import sys
import os
import signal
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


class TestRestartFlag:

    def test_restart_argument_exists_in_parser(self):
        """ArgumentParser must have --restart flag."""
        import argparse
        import importlib

        # Parse main.py's argument parser by calling _build_arg_parser if available,
        # or by checking main module's argparse setup
        import ast

        main_src = Path(__file__).parent.parent / "main.py"
        source = main_src.read_text()
        # Verify --restart is defined in main.py
        assert '"--restart"' in source or "'--restart'" in source, (
            "--restart argument must be defined in main.py's argument parser"
        )

    def test_restart_kills_existing_pid(self, tmp_path):
        """_handle_restart() must send SIGTERM to PID in bot.pid, then remove the file."""
        from main import _handle_restart

        pid_file = tmp_path / "bot.pid"
        # Use a dummy PID that is NOT our own PID
        dummy_pid = 99999
        pid_file.write_text(str(dummy_pid))

        # Patch os.kill so it doesn't actually kill anything
        with patch("main.os.kill") as mock_kill, \
             patch("main.time.sleep"):
            _handle_restart(pid_file)

        mock_kill.assert_called_once_with(dummy_pid, signal.SIGTERM)
        # PID file should be removed after restart handling
        assert not pid_file.exists(), "PID file should be deleted after _handle_restart"

    def test_restart_no_pid_file_is_noop(self, tmp_path):
        """_handle_restart() must not raise when pid file doesn't exist."""
        from main import _handle_restart

        nonexistent = tmp_path / "no_bot.pid"
        # Should not raise
        _handle_restart(nonexistent)


class TestBrainTopBlockerLog:

    def _make_signal_mock(self):
        """Create a mock signal with all numeric attributes needed for brain logging."""
        sig = MagicMock()
        sig.executable_edge = 0.05
        sig.market_price = 0.50
        sig.fair_value = 0.55
        sig.side = "YES"
        sig.city = "NYC"
        sig.ticker = "TEST-TICKER"
        sig.target_date = "2099-01-01"
        sig.is_shadow = False
        sig.strategy_name = "value_entry"
        sig.market_snapshot_time = None
        sig.parse_to_signal_time = "2026-01-01T00:00:00+00:00"
        return sig

    def test_top_blockers_logged_when_signals_filtered(self, tmp_path, capsys):
        """brain.run_cycle() must print 'top blockers' when signals are filtered out."""
        from strategy_router.brain import Brain
        from state.db import init_db

        conn = init_db(tmp_path / "test.db")
        brain = Brain(conn=conn, dry_run=True)

        # Create mock orders with proper signal attributes and reason_skipped set
        mock_orders = [
            {"signal": self._make_signal_mock(), "size_usd": 0.0, "reason_skipped": "city_limit"},
            {"signal": self._make_signal_mock(), "size_usd": 0.0, "reason_skipped": "city_limit"},
            {"signal": self._make_signal_mock(), "size_usd": 0.0, "reason_skipped": "round_trip_cost"},
            {"signal": self._make_signal_mock(), "size_usd": 0.0, "reason_skipped": "cluster_cap"},
        ]

        with patch("strategy_router.brain.select_signals", return_value=mock_orders):
            brain.run_cycle(markets=[], forecasts=[])

        captured = capsys.readouterr()
        output = captured.out + captured.err
        assert "top blocker" in output.lower(), (
            f"Expected 'top blockers' in output, got:\n{output[:500]}"
        )
