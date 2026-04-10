"""Tests for scripts/export_learning_state.py"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from state.db import init_db


def _load_module(tmp_db: Path, tmp_out: Path):
    """Load export_learning_state with patched paths."""
    spec = importlib.util.spec_from_file_location(
        "export_learning_state",
        Path("scripts/export_learning_state.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.DB_PATH = tmp_db
    mod.LEARNING_STATE_OUT = tmp_out / "learning_state.md"
    mod.VALIDATED_PARAMS_OUT = tmp_out / "validated-params.md"
    mod.FAILED_EXPERIMENTS_OUT = tmp_out / "failed-experiments.md"
    mod.KARPATHY_TSV = tmp_out / "karpathy_results.tsv"
    return mod


def _now():
    return datetime.now(timezone.utc).isoformat()


class TestGenerateLearningState:
    def test_empty_db_generates_valid_markdown(self, tmp_path):
        db = tmp_path / "test.db"
        conn = init_db(db)
        mod = _load_module(db, tmp_path)
        result = mod.generate_learning_state(conn)
        assert "# Learning State" in result
        assert "No param changes yet" in result
        assert "No settled trades yet" in result

    def test_param_versions_appear_in_output(self, tmp_path):
        db = tmp_path / "test.db"
        conn = init_db(db)
        conn.execute(
            "INSERT INTO param_versions (version, key, old_value, new_value, improvement_pct, evidence_n, applied_at) "
            "VALUES (1, 'min_executable_edge', 0.10, 0.09, 7.5, 60, ?)",
            (_now(),),
        )
        conn.commit()
        mod = _load_module(db, tmp_path)
        result = mod.generate_learning_state(conn)
        assert "min_executable_edge" in result
        assert "7.5%" in result
        assert "60" in result

    def test_trade_outcomes_worst_errors_section(self, tmp_path):
        db = tmp_path / "test.db"
        conn = init_db(db)
        for i in range(5):
            conn.execute(
                "INSERT INTO trade_outcomes "
                "(timestamp, city, market_type, side, entry_price, fair_value_at_entry, "
                "edge_at_entry, size_usd, outcome, pnl, forecast_error, model_name, lead_hours, "
                "was_edge_real, optimal_side, optimal_entry_price, strategy_name) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (_now(), "NYC", "above", "YES", 0.6, 0.4, 0.2, 100.0,
                 "WON" if i % 2 == 0 else "LOST",
                 10.0 if i % 2 == 0 else -10.0,
                 float(i + 1) * 2.5, "gfs", 48.0, 1, "YES", 0.5, "value_entry"),
            )
        conn.commit()
        mod = _load_module(db, tmp_path)
        result = mod.generate_learning_state(conn)
        assert "Worst Forecast Errors" in result
        assert "NYC" in result

    def test_city_mae_section_groups_by_city(self, tmp_path):
        db = tmp_path / "test.db"
        conn = init_db(db)
        for city in ["LA", "LA", "LA", "CHI", "CHI", "CHI"]:
            conn.execute(
                "INSERT INTO trade_outcomes "
                "(timestamp, city, market_type, side, entry_price, fair_value_at_entry, "
                "edge_at_entry, size_usd, outcome, pnl, forecast_error, model_name, lead_hours, "
                "was_edge_real, optimal_side, optimal_entry_price, strategy_name) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (_now(), city, "above", "YES", 0.6, 0.4, 0.2, 100.0,
                 "WON", 10.0, 3.0, "gfs", 48.0, 1, "YES", 0.5, "value_entry"),
            )
        conn.commit()
        mod = _load_module(db, tmp_path)
        result = mod.generate_learning_state(conn)
        assert "City-Level MAE" in result
        assert "LA" in result
        assert "CHI" in result


class TestGenerateValidatedParams:
    def test_empty_generates_placeholder(self, tmp_path):
        db = tmp_path / "test.db"
        conn = init_db(db)
        mod = _load_module(db, tmp_path)
        result = mod.generate_validated_params(conn)
        assert "validated-params" in result
        assert "None yet" in result

    def test_promoted_params_appear(self, tmp_path):
        db = tmp_path / "test.db"
        conn = init_db(db)
        conn.execute(
            "INSERT OR REPLACE INTO promoted_params (key, value, source_exp, promoted_at) "
            "VALUES ('kelly_fraction', 0.45, 'exp_apr01', ?)",
            (_now(),),
        )
        conn.commit()
        mod = _load_module(db, tmp_path)
        result = mod.generate_validated_params(conn)
        assert "kelly_fraction" in result
        assert "0.4500" in result
        assert "exp_apr01" in result


class TestGenerateFailedExperiments:
    def test_missing_tsv_generates_placeholder(self, tmp_path):
        db = tmp_path / "test.db"
        mod = _load_module(db, tmp_path)
        result = mod.generate_failed_experiments()
        assert "failed-experiments" in result
        assert "karpathy_results.tsv is empty or missing" in result

    def test_revert_rows_appear(self, tmp_path):
        db = tmp_path / "test.db"
        tsv = tmp_path / "karpathy_results.tsv"
        tsv.write_text(
            "commit\tavg_pnl_2nd\ttrades_2nd\twin_rate_2nd\ttotal_pnl\tstatus\tdescription\n"
            "abc123\t0.25\t200\t0.90\t50.00\trevert\tremove_LA_worse\n"
            "def456\t0.40\t200\t0.92\t80.00\tkeep\tkelly_0.4_better\n"
        )
        mod = _load_module(db, tmp_path)
        result = mod.generate_failed_experiments()
        assert "abc123" in result
        assert "remove_LA_worse" in result
        assert "def456" not in result  # kept experiments excluded

    def test_keep_rows_excluded(self, tmp_path):
        db = tmp_path / "test.db"
        tsv = tmp_path / "karpathy_results.tsv"
        tsv.write_text(
            "commit\tavg_pnl_2nd\ttrades_2nd\twin_rate_2nd\ttotal_pnl\tstatus\tdescription\n"
            "aaa111\t0.50\t300\t0.95\t150.00\tkeep\tbest_experiment\n"
        )
        mod = _load_module(db, tmp_path)
        result = mod.generate_failed_experiments()
        assert "aaa111" not in result


class TestMainWritesFiles:
    def test_main_creates_all_three_files(self, tmp_path, monkeypatch):
        db = tmp_path / "test.db"
        init_db(db)
        mod = _load_module(db, tmp_path)
        monkeypatch.setattr(mod, "DB_PATH", db)
        mod.main()
        assert (tmp_path / "learning_state.md").exists()
        assert (tmp_path / "validated-params.md").exists()
        assert (tmp_path / "failed-experiments.md").exists()
