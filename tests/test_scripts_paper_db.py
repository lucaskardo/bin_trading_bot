"""Tests for paper-DB script hardening (preflight fixes 1-3)."""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Fix 1: full_health_check.py defaults to paper_bot.db
# ---------------------------------------------------------------------------

def test_full_health_check_uses_paper_db_by_default():
    """full_health_check.py should default to data/paper_bot.db, not data/bot.db."""
    result = subprocess.run(
        [sys.executable, "scripts/full_health_check.py", "--dry-run-db-path"],
        capture_output=True, text=True, timeout=30,
    )
    # The script must print the DB path it will use. Default must be paper_bot.db.
    assert "paper_bot.db" in (result.stdout + result.stderr)
    assert "data/bot.db" not in (result.stdout + result.stderr).replace("paper_bot.db", "")


def test_full_health_check_accepts_db_flag():
    """--db flag must override the default."""
    result = subprocess.run(
        [sys.executable, "scripts/full_health_check.py", "--db", "data/other.db", "--dry-run-db-path"],
        capture_output=True, text=True, timeout=30,
    )
    assert "data/other.db" in (result.stdout + result.stderr)


def test_full_health_check_has_no_home_repo_escape_contract():
    src = Path("scripts/full_health_check.py").read_text(encoding="utf-8")
    assert "weather_trading_bot" not in src
    assert "Path(__file__).resolve().parent.parent" in src
    assert 'pgrep", "-f", "main.py.*--loop"' not in src


# ---------------------------------------------------------------------------
# Fix 2: validate_settlements.py warmup-aware
# ---------------------------------------------------------------------------

def test_validate_settlements_warmup_exits_zero():
    """During warmup (paper runtime < 14 days OR < 20 total settlements),
    validate_settlements.py must exit 0 even with sparse residuals, but still
    print a 'WARMUP MODE' header so cron logs are distinguishable."""
    tmp = tempfile.mkdtemp()
    try:
        db_path = os.path.join(tmp, "paper_warmup.db")
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE settlement_cache (target_date TEXT, city TEXT);
            CREATE TABLE forecast_residuals (lead_bucket TEXT, source_env TEXT);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY, status TEXT, target_date TEXT,
                source_env TEXT, opened_at TEXT
            );
            INSERT INTO settlement_cache VALUES (date('now','-1 day'), 'NYC');
            INSERT INTO positions(status, target_date, source_env, opened_at)
                VALUES ('OPENED', date('now','+5 days'), 'paper', datetime('now','-2 days'));
        """)
        conn.commit()
        conn.close()
        result = subprocess.run(
            [sys.executable, "scripts/validate_settlements.py", "--db", db_path],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, f"warmup should exit 0, got {result.returncode}: {result.stdout}{result.stderr}"
        assert "WARMUP" in result.stdout.upper()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_validate_settlements_strict_after_warmup():
    """After warmup (paper runtime >= 14 days AND >= 20 settlements),
    sparse residuals must still fail the check (exit non-zero)."""
    tmp = tempfile.mkdtemp()
    try:
        db_path = os.path.join(tmp, "paper_mature.db")
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE settlement_cache (target_date TEXT, city TEXT);
            CREATE TABLE forecast_residuals (lead_bucket TEXT, source_env TEXT);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY, status TEXT, target_date TEXT,
                source_env TEXT, opened_at TEXT
            );
            INSERT INTO positions(status, target_date, source_env, opened_at)
                VALUES ('WON', date('now','-1 day'), 'paper', datetime('now','-20 days'));
        """)
        for i in range(25):
            conn.execute("INSERT INTO settlement_cache VALUES (date('now','-1 day'), 'CITY'||?)", (i,))
            conn.execute(
                "INSERT INTO positions(status, target_date, source_env, opened_at) VALUES "
                "('WON', date('now','-1 day'), 'paper', datetime('now','-15 days'))"
            )
        conn.commit()
        conn.close()
        result = subprocess.run(
            [sys.executable, "scripts/validate_settlements.py", "--db", db_path],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode != 0, f"mature mode with sparse residuals should exit non-zero, got 0: {result.stdout}"
        assert "WARMUP" not in result.stdout.upper()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Fix 3: daily_paper_check.py strategy-silence alarm
# ---------------------------------------------------------------------------

def test_daily_paper_check_flags_strategy_silence():
    """A strategy with 0 signals and 0 rejections across 50+ cycles should fail the check."""
    tmp = tempfile.mkdtemp()
    try:
        db_path = os.path.join(tmp, "paper_silent.db")
        conn = sqlite3.connect(db_path)
        # Minimal schema daily_paper_check reads
        conn.executescript("""
            CREATE TABLE portfolio (id INTEGER PRIMARY KEY, bankroll REAL, cash_available REAL, total_pnl REAL);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY, status TEXT, realized_pnl REAL,
                source_env TEXT, opened_at TEXT, closed_at TEXT,
                size_usd REAL DEFAULT 0, entry_fees REAL DEFAULT 0
            );
            CREATE TABLE cycle_history (timestamp TEXT);
            CREATE TABLE component_health (component TEXT, status TEXT, ts TEXT, detail TEXT, cycle_id TEXT);
            INSERT INTO portfolio VALUES (1, 10000.0, 10000.0, 0.0);
            INSERT INTO cycle_history VALUES (datetime('now','-1 minute'));
        """)
        # Simulate 60 cycles where value_entry has been silent
        for i in range(60):
            conn.execute(
                "INSERT INTO component_health VALUES ('strategy_value_entry','ran',datetime('now','-'||?||' minutes'),'signals=0',NULL)",
                (60 - i,)
            )
            conn.execute(
                "INSERT INTO component_health VALUES ('strategy_cross_city','ran',datetime('now','-'||?||' minutes'),'signals=5',NULL)",
                (60 - i,)
            )
        conn.commit()
        conn.close()
        result = subprocess.run(
            [sys.executable, "scripts/daily_paper_check.py", "--db", db_path],
            capture_output=True, text=True, timeout=30,
        )
        # Silent value_entry should cause non-zero exit
        assert result.returncode != 0, f"silent strategy should fail, got 0: {result.stdout}"
        assert "value_entry" in result.stdout.lower()
        assert "silen" in result.stdout.lower() or "0 signal" in result.stdout.lower()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_paper_diagnostic_defaults_to_paper_db_contract():
    src = Path("scripts/paper_diagnostic.py").read_text(encoding="utf-8")
    assert 'default="data/paper_bot.db"' in src
    assert 'default="data/bot.db"' not in src


def test_daily_paper_check_ignores_exit_only_strategies():
    """convergence_exit and model_release having 0 signals must NOT trip the alarm."""
    tmp = tempfile.mkdtemp()
    try:
        db_path = os.path.join(tmp, "paper_exit_zero.db")
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE portfolio (id INTEGER PRIMARY KEY, bankroll REAL, cash_available REAL, total_pnl REAL);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY, status TEXT, realized_pnl REAL,
                source_env TEXT, opened_at TEXT, closed_at TEXT,
                size_usd REAL DEFAULT 0, entry_fees REAL DEFAULT 0
            );
            CREATE TABLE cycle_history (timestamp TEXT);
            CREATE TABLE component_health (component TEXT, status TEXT, ts TEXT, detail TEXT, cycle_id TEXT);
            INSERT INTO portfolio VALUES (1, 10000.0, 10000.0, 0.0);
            INSERT INTO cycle_history VALUES (datetime('now','-1 minute'));
        """)
        for i in range(60):
            # Entry strategies healthy
            for s in ('value_entry', 'cross_city', 'disagreement'):
                conn.execute(
                    "INSERT INTO component_health VALUES ('strategy_'||?,'ran',datetime('now','-'||?||' minutes'),'signals=3',NULL)",
                    (s, 60 - i)
                )
            # Exit-only strategies silent (correct behavior)
            for s in ('convergence_exit', 'model_release'):
                conn.execute(
                    "INSERT INTO component_health VALUES ('strategy_'||?,'ran',datetime('now','-'||?||' minutes'),'signals=0',NULL)",
                    (s, 60 - i)
                )
        conn.commit()
        conn.close()
        result = subprocess.run(
            [sys.executable, "scripts/daily_paper_check.py", "--db", db_path],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, f"exit-only strategies silent should NOT fail: {result.stdout}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_daily_paper_check_exempt_strategies_silent_with_watched_healthy():
    """Exempt strategies (convergence_exit, model_release) silent while watched healthy → exit 0."""
    tmp = tempfile.mkdtemp()
    try:
        db_path = os.path.join(tmp, "paper_exempt_healthy.db")
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE portfolio (id INTEGER PRIMARY KEY, bankroll REAL, cash_available REAL, total_pnl REAL);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY, status TEXT, realized_pnl REAL,
                source_env TEXT, opened_at TEXT, closed_at TEXT,
                size_usd REAL DEFAULT 0, entry_fees REAL DEFAULT 0
            );
            CREATE TABLE cycle_history (timestamp TEXT);
            CREATE TABLE component_health (component TEXT, status TEXT, ts TEXT, detail TEXT, cycle_id TEXT);
            INSERT INTO portfolio VALUES (1, 10000.0, 10000.0, 0.0);
            INSERT INTO cycle_history VALUES (datetime('now','-1 minute'));
        """)
        for i in range(60):
            for s in ('value_entry', 'cross_city', 'disagreement'):
                conn.execute(
                    "INSERT INTO component_health VALUES ('strategy_'||?,'ran',datetime('now','-'||?||' minutes'),'signals=3',NULL)",
                    (s, 60 - i)
                )
            for s in ('convergence_exit', 'model_release'):
                conn.execute(
                    "INSERT INTO component_health VALUES ('strategy_'||?,'ran',datetime('now','-'||?||' minutes'),'signals=0',NULL)",
                    (s, 60 - i)
                )
        conn.commit()
        conn.close()
        result = subprocess.run(
            [sys.executable, "scripts/daily_paper_check.py", "--db", db_path],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, (
            f"exempt strategies silent + watched healthy must exit 0: {result.stdout}"
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_daily_paper_check_rejections_prevent_silence_alarm():
    """Watched strategies with signals=0 but rejections present → exit 0 (rejections rescue silence)."""
    tmp = tempfile.mkdtemp()
    try:
        db_path = os.path.join(tmp, "paper_rejections.db")
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE portfolio (id INTEGER PRIMARY KEY, bankroll REAL, cash_available REAL, total_pnl REAL);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY, status TEXT, realized_pnl REAL,
                source_env TEXT, opened_at TEXT, closed_at TEXT,
                size_usd REAL DEFAULT 0, entry_fees REAL DEFAULT 0
            );
            CREATE TABLE cycle_history (timestamp TEXT);
            CREATE TABLE component_health (component TEXT, status TEXT, ts TEXT, detail TEXT, cycle_id TEXT);
            INSERT INTO portfolio VALUES (1, 10000.0, 10000.0, 0.0);
            INSERT INTO cycle_history VALUES (datetime('now','-1 minute'));
        """)
        for i in range(60):
            for s in ('value_entry', 'cross_city', 'disagreement'):
                conn.execute(
                    "INSERT INTO component_health VALUES ('strategy_'||?,'ran',datetime('now','-'||?||' minutes'),'signals=0 rejections=filter:42',NULL)",
                    (s, 60 - i)
                )
            for s in ('convergence_exit', 'model_release'):
                conn.execute(
                    "INSERT INTO component_health VALUES ('strategy_'||?,'ran',datetime('now','-'||?||' minutes'),'signals=2',NULL)",
                    (s, 60 - i)
                )
        conn.commit()
        conn.close()
        result = subprocess.run(
            [sys.executable, "scripts/daily_paper_check.py", "--db", db_path],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, (
            f"signals=0 with rejections present must exit 0 (not a silence): {result.stdout}"
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_daily_paper_check_all_watched_silent_no_rejections():
    """ALL watched strategies silent (signals=0, no rejections) for 60 cycles → exit non-zero with SILENT in output."""
    tmp = tempfile.mkdtemp()
    try:
        db_path = os.path.join(tmp, "paper_all_silent.db")
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE portfolio (id INTEGER PRIMARY KEY, bankroll REAL, cash_available REAL, total_pnl REAL);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY, status TEXT, realized_pnl REAL,
                source_env TEXT, opened_at TEXT, closed_at TEXT,
                size_usd REAL DEFAULT 0, entry_fees REAL DEFAULT 0
            );
            CREATE TABLE cycle_history (timestamp TEXT);
            CREATE TABLE component_health (component TEXT, status TEXT, ts TEXT, detail TEXT, cycle_id TEXT);
            INSERT INTO portfolio VALUES (1, 10000.0, 10000.0, 0.0);
            INSERT INTO cycle_history VALUES (datetime('now','-1 minute'));
        """)
        for i in range(60):
            for s in ('value_entry', 'cross_city', 'disagreement'):
                conn.execute(
                    "INSERT INTO component_health VALUES ('strategy_'||?,'ran',datetime('now','-'||?||' minutes'),'signals=0',NULL)",
                    (s, 60 - i)
                )
            for s in ('convergence_exit', 'model_release'):
                conn.execute(
                    "INSERT INTO component_health VALUES ('strategy_'||?,'ran',datetime('now','-'||?||' minutes'),'signals=2',NULL)",
                    (s, 60 - i)
                )
        conn.commit()
        conn.close()
        result = subprocess.run(
            [sys.executable, "scripts/daily_paper_check.py", "--db", db_path],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode != 0, (
            f"all watched strategies silent must exit non-zero: {result.stdout}"
        )
        output_lower = result.stdout.lower()
        assert "silent" in output_lower, f"'SILENT' not found in output: {result.stdout}"
        # All three watched strategies must be flagged
        for s in ('value_entry', 'cross_city', 'disagreement'):
            assert s in output_lower, f"strategy '{s}' not flagged in output: {result.stdout}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
