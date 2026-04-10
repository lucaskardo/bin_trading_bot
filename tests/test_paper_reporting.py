"""Tests for Phase 6: Paper run operational reporting.

Verifies:
1. Each run_once() cycle appends a JSONL line to data/paper_run.jsonl
2. JSONL entry contains required fields (cycle_number, duration_s, signals, bankroll)
3. _generate_run_summary() returns aggregate stats across a JSONL log
4. autoloop() handles KeyboardInterrupt gracefully (calls _generate_run_summary)
5. JSONL log is paper-mode only (not written in live mode)
"""

import sys
import json
import signal
import threading
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


PAPER_RUN_LOG = Path("data/paper_run.jsonl")


class TestPaperRunJsonl:

    def test_run_once_appends_jsonl(self, tmp_path, monkeypatch):
        """run_once() in paper mode must append a line to data/paper_run.jsonl."""
        log_file = tmp_path / "paper_run.jsonl"
        monkeypatch.setattr("main.PAPER_RUN_LOG", log_file)

        from state.db import init_db
        import main as _main

        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        # Minimal mock: suppress heavy network calls
        with patch.object(_main, "_fetch_markets", return_value=[]), \
             patch.object(_main, "_fetch_forecasts", return_value=[]), \
             patch.object(_main, "_settle_expired_positions", return_value=({}, [])), \
             patch.object(_main, "_write_cycle_metrics"), \
             patch.object(_main, "migrate_from_json"), \
             patch.object(_main, "_maybe_run_autoresearch"), \
             patch.object(_main, "startup_checks"), \
             patch.object(_main, "rotate_backup"), \
             patch.object(_main, "load_promoted_params", create=True) if hasattr(_main, "load_promoted_params") else patch("builtins.open", new=open):
            _main.run_once(paper=True, conn=conn)

        assert log_file.exists(), "paper_run.jsonl was not created"
        lines = log_file.read_text().strip().splitlines()
        assert len(lines) >= 1, "Expected at least one line in paper_run.jsonl"

    def test_jsonl_entry_has_required_fields(self, tmp_path, monkeypatch):
        """Each JSONL entry must contain cycle_number, duration_s, signals_generated, bankroll."""
        log_file = tmp_path / "paper_run.jsonl"
        monkeypatch.setattr("main.PAPER_RUN_LOG", log_file)

        from state.db import init_db
        import main as _main

        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        with patch.object(_main, "_fetch_markets", return_value=[]), \
             patch.object(_main, "_fetch_forecasts", return_value=[]), \
             patch.object(_main, "_settle_expired_positions", return_value=({}, [])), \
             patch.object(_main, "_write_cycle_metrics"), \
             patch.object(_main, "migrate_from_json"), \
             patch.object(_main, "_maybe_run_autoresearch"), \
             patch.object(_main, "startup_checks"), \
             patch.object(_main, "rotate_backup"):
            _main.run_once(paper=True, cycle_number=3, conn=conn)

        lines = log_file.read_text().strip().splitlines()
        entry = json.loads(lines[-1])

        required_fields = {"cycle_number", "duration_s", "signals_generated", "bankroll"}
        missing = required_fields - set(entry.keys())
        assert not missing, f"JSONL entry missing fields: {missing}"
        assert entry["cycle_number"] == 3
        assert entry["duration_s"] >= 0

    def test_live_mode_does_not_write_jsonl(self, tmp_path, monkeypatch):
        """Live mode must NOT write to paper_run.jsonl."""
        log_file = tmp_path / "paper_run.jsonl"
        monkeypatch.setattr("main.PAPER_RUN_LOG", log_file)

        from state.db import init_db
        import main as _main
        from execution.exchange_executor import PolymarketExecutor

        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        mock_executor = MagicMock(spec=PolymarketExecutor)

        with patch.object(_main, "_fetch_markets", return_value=[]), \
             patch.object(_main, "_fetch_forecasts", return_value=[]), \
             patch.object(_main, "_settle_expired_positions", return_value=({}, [])), \
             patch.object(_main, "_write_cycle_metrics"), \
             patch.object(_main, "migrate_from_json"), \
             patch.object(_main, "_maybe_run_autoresearch"), \
             patch.object(_main, "startup_checks"), \
             patch.object(_main, "rotate_backup"), \
             patch("execution.exchange_executor.PolymarketExecutor", return_value=mock_executor):
            try:
                _main.run_once(paper=False, live=True, conn=conn)
            except Exception:
                pass  # May fail due to missing live keys — we only care about the log

        assert not log_file.exists() or log_file.read_text().strip() == "", (
            "paper_run.jsonl must NOT be written in live mode"
        )


class TestGenerateRunSummary:

    def _write_log(self, log_file: Path, entries: list[dict]) -> None:
        log_file.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

    def test_summary_returns_cycle_count(self, tmp_path):
        """_generate_run_summary() must return total_cycles equal to number of JSONL lines."""
        import main as _main

        log_file = tmp_path / "paper_run.jsonl"
        entries = [
            {"cycle_number": i, "duration_s": 5.0, "signals_generated": 2,
             "executed": 1, "exits": 0, "bankroll": 1000.0 + i}
            for i in range(1, 6)
        ]
        self._write_log(log_file, entries)

        summary = _main._generate_run_summary(log_file)
        assert summary["total_cycles"] == 5, (
            f"Expected total_cycles=5, got {summary['total_cycles']}"
        )

    def test_summary_totals_signals_and_trades(self, tmp_path):
        """_generate_run_summary() must sum signals and executed trades."""
        import main as _main

        log_file = tmp_path / "paper_run.jsonl"
        entries = [
            {"cycle_number": 1, "duration_s": 3.0, "signals_generated": 4, "executed": 2,
             "exits": 1, "bankroll": 1010.0},
            {"cycle_number": 2, "duration_s": 4.0, "signals_generated": 6, "executed": 3,
             "exits": 0, "bankroll": 1020.0},
        ]
        self._write_log(log_file, entries)

        summary = _main._generate_run_summary(log_file)
        assert summary["total_signals"] == 10
        assert summary["total_trades"] == 5
        assert summary["total_exits"] == 1

    def test_summary_final_bankroll(self, tmp_path):
        """_generate_run_summary() must report the final bankroll from the last entry."""
        import main as _main

        log_file = tmp_path / "paper_run.jsonl"
        entries = [
            {"cycle_number": 1, "duration_s": 2.0, "signals_generated": 0, "executed": 0,
             "exits": 0, "bankroll": 1000.0},
            {"cycle_number": 2, "duration_s": 3.0, "signals_generated": 3, "executed": 1,
             "exits": 0, "bankroll": 1045.0},
        ]
        self._write_log(log_file, entries)

        summary = _main._generate_run_summary(log_file)
        assert summary["final_bankroll"] == pytest.approx(1045.0, abs=0.01)

    def test_summary_empty_log(self, tmp_path):
        """_generate_run_summary() handles empty/missing log gracefully."""
        import main as _main

        log_file = tmp_path / "nonexistent.jsonl"
        summary = _main._generate_run_summary(log_file)
        assert summary["total_cycles"] == 0


class TestAutoloopSigint:

    def test_autoloop_prints_summary_on_sigint(self, tmp_path, monkeypatch, capsys):
        """autoloop() must print a run summary when interrupted by KeyboardInterrupt."""
        import main as _main

        log_file = tmp_path / "paper_run.jsonl"
        monkeypatch.setattr("main.PAPER_RUN_LOG", log_file)

        # Write two completed cycles to the log
        entries = [
            {"cycle_number": 1, "duration_s": 2.0, "signals_generated": 3, "executed": 1,
             "exits": 0, "bankroll": 1010.0},
            {"cycle_number": 2, "duration_s": 3.0, "signals_generated": 5, "executed": 2,
             "exits": 1, "bankroll": 1020.0},
        ]
        log_file.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

        call_count = [0]

        def mock_run_once(**kwargs):
            call_count[0] += 1
            if call_count[0] >= 2:
                raise KeyboardInterrupt
            return {"signals_generated": 3, "executed": 1, "exits": 0,
                    "bankroll": 1010.0, "open_positions_count": 0,
                    "markets_fetched": 5, "forecasts_fetched": 3}

        with patch.object(_main, "_acquire_pid_lock"), \
             patch.object(_main, "_print_config"), \
             patch.object(_main, "init_db", return_value=MagicMock()), \
             patch.object(_main, "_check_kill_switch", return_value=None), \
             patch.object(_main, "_post_last_cycle"), \
             patch.object(_main, "_check_cycle_health"), \
             patch.object(_main, "run_once", side_effect=mock_run_once), \
             patch("time.sleep"):
            _main.autoloop(interval_seconds=1, paper=True)

        captured = capsys.readouterr()
        assert "summary" in captured.out.lower() or "cycles" in captured.out.lower(), (
            "autoloop() should print a run summary when interrupted"
        )
