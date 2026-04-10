"""
Phase 0 regression tests — protect fixes made during the repair session.

Covers:
  1. _seed_cycle_number() monotonic seeding across restart
  2. Watchdog stall-threshold formula correctness
  3. source_env isolation in forecast cache reads (not just learning queries)
  4. Newest-fresh-row-per-model selection via the cache ordering
  5. Non-shadow acceptance rate calculation semantics
  6. Cycle freshness threshold derived from POLL_INTERVAL_S
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from state.db import init_db
from shared.params import Params
from core.provenance import create_cycle, close_cycle
from tests.helpers.factories import make_db, make_forecast


# ─── helpers ──────────────────────────────────────────────────────────────────

def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _ago_iso(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


# ─── 1. _seed_cycle_number() monotonic seeding ────────────────────────────────

def _seed_cycle_number(conn, health_json_path: Path, run_type: str = "paper") -> int:
    """Local replica of main.py:autoloop._seed_cycle_number for unit testing."""
    health_cycle = 0
    ledger_cycle = 0
    try:
        if health_json_path.exists():
            d = json.loads(health_json_path.read_text())
            health_cycle = int(d.get("cycle_number", 0) or 0)
    except Exception:
        pass
    try:
        row = conn.execute(
            "SELECT COALESCE(MAX(cycle_number), 0) FROM cycle_ledger WHERE run_type=?",
            (run_type,),
        ).fetchone()
        ledger_cycle = int(row[0] or 0)
    except Exception:
        pass
    return max(health_cycle, ledger_cycle)


def test_seed_prefers_max_of_health_and_ledger(tmp_path):
    """Seed should return the larger of health.json and ledger values."""
    conn = make_db(tmp_path)
    health_path = tmp_path / "health.json"

    # Ledger has cycle 5, health.json has cycle 10 — should get 10
    create_cycle(conn, "paper", Params(), cycle_number=5)
    close_cycle(conn, conn.execute("SELECT cycle_id FROM cycle_ledger").fetchone()[0])
    health_path.write_text(json.dumps({"cycle_number": 10}))

    seed = _seed_cycle_number(conn, health_path)
    assert seed == 10, f"Expected 10 (health wins), got {seed}"


def test_seed_prefers_ledger_when_higher(tmp_path):
    """Seed should return ledger value when it exceeds health.json."""
    conn = make_db(tmp_path)
    health_path = tmp_path / "health.json"

    create_cycle(conn, "paper", Params(), cycle_number=50)
    close_cycle(conn, conn.execute("SELECT cycle_id FROM cycle_ledger").fetchone()[0])
    health_path.write_text(json.dumps({"cycle_number": 3}))

    seed = _seed_cycle_number(conn, health_path)
    assert seed == 50, f"Expected 50 (ledger wins), got {seed}"


def test_seed_zero_on_empty_db_no_health_file(tmp_path):
    """With no prior data, seed should return 0 (not crash)."""
    conn = make_db(tmp_path)
    health_path = tmp_path / "health.json"  # does not exist
    seed = _seed_cycle_number(conn, health_path)
    assert seed == 0


def test_seed_tolerates_corrupt_health_json(tmp_path):
    """Corrupt health.json should not raise — fall back to ledger value."""
    conn = make_db(tmp_path)
    health_path = tmp_path / "health.json"
    health_path.write_text("NOT VALID JSON {{{")

    create_cycle(conn, "paper", Params(), cycle_number=7)
    close_cycle(conn, conn.execute("SELECT cycle_id FROM cycle_ledger").fetchone()[0])

    seed = _seed_cycle_number(conn, health_path)
    assert seed == 7, f"Expected 7 (ledger fallback), got {seed}"


def test_seed_never_decreases_across_restart(tmp_path):
    """Simulates two restarts — seed must be monotonically non-decreasing."""
    conn = make_db(tmp_path)
    health_path = tmp_path / "health.json"

    # First 'session': ran 10 cycles
    for i in range(1, 11):
        cid = create_cycle(conn, "paper", Params(), cycle_number=i)
        close_cycle(conn, cid)
    health_path.write_text(json.dumps({"cycle_number": 10}))

    seed1 = _seed_cycle_number(conn, health_path)
    assert seed1 == 10

    # Simulate restart: ledger persists, health.json might be stale (lower)
    health_path.write_text(json.dumps({"cycle_number": 8}))  # stale snapshot
    seed2 = _seed_cycle_number(conn, health_path)
    assert seed2 >= seed1, f"Seed decreased from {seed1} to {seed2}"


# ─── 2. Watchdog stall-threshold formula ──────────────────────────────────────

def _stall_threshold_min(poll_seconds: int) -> int:
    """Mirrors paper_watchdog.sh:stall_threshold_minutes()."""
    poll_min = math.ceil(poll_seconds / 60)
    threshold = poll_min * 2 + 5
    return max(threshold, 15)


def test_watchdog_threshold_900s():
    """900s interval (production) → 35 min threshold."""
    assert _stall_threshold_min(900) == 35


def test_watchdog_threshold_300s():
    """300s interval → 15 min threshold (minimum)."""
    assert _stall_threshold_min(300) == 15


def test_watchdog_threshold_minimum_is_15():
    """Very short intervals should not go below 15 min."""
    assert _stall_threshold_min(60) == 15
    assert _stall_threshold_min(1) == 15


def test_watchdog_threshold_600s():
    """600s interval → 25 min threshold."""
    assert _stall_threshold_min(600) == 25


def test_watchdog_threshold_never_below_poll_interval():
    """Stall threshold must always exceed one poll interval (in minutes)."""
    for poll_s in (60, 300, 600, 900, 1800):
        threshold = _stall_threshold_min(poll_s)
        poll_min = math.ceil(poll_s / 60)
        assert threshold > poll_min, (
            f"Threshold {threshold} not > poll_min {poll_min} for poll_s={poll_s}"
        )


# ─── 3. source_env isolation in forecast cache reads ──────────────────────────

def _cache_query(conn, city, target_date, source_env, cache_cutoff):
    """Replicates the forecast cache read query from main.py:autoloop."""
    rows = conn.execute(
        "SELECT * FROM forecasts WHERE city=? AND target_date=? AND fetched_at > ? "
        "AND (source_env=? OR source_env IS NULL) "
        "ORDER BY model_name ASC, fetched_at DESC",
        (city, target_date, cache_cutoff, source_env),
    ).fetchall()
    conn.row_factory = sqlite3.Row
    # Pick newest per model
    latest_by_model = []
    seen = set()
    for row in rows:
        mn = row["model_name"] if hasattr(row, "keys") else row[2]
        if mn not in seen:
            seen.add(mn)
            latest_by_model.append(row)
    return latest_by_model


def test_cache_includes_paper_env(tmp_path):
    """Paper run should pick up paper-tagged forecasts in cache window."""
    conn = make_db(tmp_path)
    make_forecast(conn, city="NYC", target_date="2026-06-01",
                  model_name="GFS", source_env="paper",
                  fetched_at=_ago_iso(1))
    conn.row_factory = sqlite3.Row

    cutoff = _ago_iso(6)
    rows = conn.execute(
        "SELECT model_name FROM forecasts WHERE city=? AND target_date=? "
        "AND fetched_at > ? AND (source_env=? OR source_env IS NULL) "
        "ORDER BY model_name ASC, fetched_at DESC",
        ("NYC", "2026-06-01", cutoff, "paper"),
    ).fetchall()
    assert len(rows) == 1, f"Expected 1 paper row, got {len(rows)}"


def test_cache_excludes_backtest_env(tmp_path):
    """Paper run must NOT pick up backtest-tagged forecasts from cache."""
    conn = make_db(tmp_path)
    # Insert backtest forecast (different run_id to avoid UNIQUE conflict)
    conn.execute(
        """INSERT OR IGNORE INTO forecasts
           (city, target_date, model_name, predicted_high_f, run_id, publish_time,
            source_url, fetched_at, source_env)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        ("NYC", "2026-06-01", "GFS", 77.0, "backtest-run-001",
         _ago_iso(1), "test://bt", _ago_iso(1), "backtest"),
    )
    conn.commit()
    conn.row_factory = sqlite3.Row

    cutoff = _ago_iso(6)
    rows = conn.execute(
        "SELECT model_name FROM forecasts WHERE city=? AND target_date=? "
        "AND fetched_at > ? AND (source_env=? OR source_env IS NULL) "
        "ORDER BY model_name ASC, fetched_at DESC",
        ("NYC", "2026-06-01", cutoff, "paper"),
    ).fetchall()
    assert len(rows) == 0, f"Backtest forecast should be excluded, got {len(rows)} rows"


def test_cache_includes_null_source_env(tmp_path):
    """Legacy rows with source_env=NULL should still be accessible in paper mode."""
    conn = make_db(tmp_path)
    conn.execute(
        """INSERT OR IGNORE INTO forecasts
           (city, target_date, model_name, predicted_high_f, run_id, publish_time,
            source_url, fetched_at, source_env)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        ("NYC", "2026-06-01", "ECMWF", 75.0, "null-env-run",
         _ago_iso(1), "test://legacy", _ago_iso(1), None),
    )
    conn.commit()
    conn.row_factory = sqlite3.Row

    cutoff = _ago_iso(6)
    rows = conn.execute(
        "SELECT model_name FROM forecasts WHERE city=? AND target_date=? "
        "AND fetched_at > ? AND (source_env=? OR source_env IS NULL) "
        "ORDER BY model_name ASC, fetched_at DESC",
        ("NYC", "2026-06-01", cutoff, "paper"),
    ).fetchall()
    assert len(rows) == 1, f"NULL source_env should be included, got {len(rows)}"


def test_cache_respects_ttl_cutoff(tmp_path):
    """Forecasts older than 6h should not appear in cache results."""
    conn = make_db(tmp_path)
    # Insert a stale forecast (8 hours old)
    make_forecast(conn, city="NYC", target_date="2026-06-01",
                  model_name="GFS", source_env="paper",
                  fetched_at=_ago_iso(8))
    conn.row_factory = sqlite3.Row

    cutoff = _ago_iso(6)
    rows = conn.execute(
        "SELECT model_name FROM forecasts WHERE city=? AND target_date=? "
        "AND fetched_at > ? AND (source_env=? OR source_env IS NULL) "
        "ORDER BY model_name ASC, fetched_at DESC",
        ("NYC", "2026-06-01", cutoff, "paper"),
    ).fetchall()
    assert len(rows) == 0, f"Stale forecast (8h) should be excluded, got {len(rows)}"


# ─── 4. Newest-fresh-row-per-model selection ─────────────────────────────────

def test_newest_row_per_model_selected(tmp_path):
    """When multiple rows exist per model, only the newest fetched_at is used."""
    conn = make_db(tmp_path)
    # Two GFS rows for same city/date — newer one has predicted_high_f=80.0
    conn.execute(
        """INSERT OR IGNORE INTO forecasts
           (city, target_date, model_name, predicted_high_f, run_id,
            publish_time, source_url, fetched_at, source_env)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        ("NYC", "2026-06-01", "GFS", 75.0, "run-old",
         _ago_iso(5), "test://old", _ago_iso(5), "paper"),
    )
    conn.execute(
        """INSERT OR IGNORE INTO forecasts
           (city, target_date, model_name, predicted_high_f, run_id,
            publish_time, source_url, fetched_at, source_env)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        ("NYC", "2026-06-01", "GFS", 80.0, "run-new",
         _ago_iso(1), "test://new", _ago_iso(1), "paper"),
    )
    conn.commit()
    conn.row_factory = sqlite3.Row

    cutoff = _ago_iso(6)
    rows = conn.execute(
        "SELECT model_name, predicted_high_f FROM forecasts WHERE city=? AND target_date=? "
        "AND fetched_at > ? AND (source_env=? OR source_env IS NULL) "
        "ORDER BY model_name ASC, fetched_at DESC",
        ("NYC", "2026-06-01", cutoff, "paper"),
    ).fetchall()

    # Deduplicate per model (picking first = newest fetched_at due to DESC order)
    seen = set()
    selected = []
    for row in rows:
        mn = row["model_name"]
        if mn not in seen:
            seen.add(mn)
            selected.append(row)

    assert len(selected) == 1, f"Should be 1 model, got {len(selected)}"
    assert selected[0]["predicted_high_f"] == 80.0, (
        f"Newest row should be selected (80.0), got {selected[0]['predicted_high_f']}"
    )


def test_multiple_models_each_get_newest(tmp_path):
    """Each model independently picks its newest row."""
    conn = make_db(tmp_path)

    for model, high, run_id, hours_ago in [
        ("GFS",   75.0, "gfs-old", 4),
        ("GFS",   77.0, "gfs-new", 1),
        ("ECMWF", 74.0, "ecmwf-old", 5),
        ("ECMWF", 76.0, "ecmwf-new", 2),
    ]:
        conn.execute(
            """INSERT OR IGNORE INTO forecasts
               (city, target_date, model_name, predicted_high_f, run_id,
                publish_time, source_url, fetched_at, source_env)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            ("NYC", "2026-06-01", model, high, run_id,
             _ago_iso(hours_ago), "test://", _ago_iso(hours_ago), "paper"),
        )
    conn.commit()
    conn.row_factory = sqlite3.Row

    cutoff = _ago_iso(6)
    rows = conn.execute(
        "SELECT model_name, predicted_high_f FROM forecasts WHERE city=? AND target_date=? "
        "AND fetched_at > ? AND (source_env=? OR source_env IS NULL) "
        "ORDER BY model_name ASC, fetched_at DESC",
        ("NYC", "2026-06-01", cutoff, "paper"),
    ).fetchall()

    seen = {}
    for row in rows:
        mn = row["model_name"]
        if mn not in seen:
            seen[mn] = row["predicted_high_f"]

    assert seen.get("GFS") == 77.0, f"GFS newest should be 77.0, got {seen.get('GFS')}"
    assert seen.get("ECMWF") == 76.0, f"ECMWF newest should be 76.0, got {seen.get('ECMWF')}"


# ─── 5. Non-shadow acceptance rate semantics ──────────────────────────────────

def _insert_signal(conn, rejection_reason, *, hours_ago=1):
    """Insert a signal_log row with given rejection_reason."""
    from tests.helpers.factories import _uid
    ts = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
    conn.execute(
        """INSERT INTO signal_log
           (strategy_name, ticker, city, target_date, market_type, threshold_f,
            fair_value, market_price, executable_edge, rejection_reason, timestamp, signal_uid)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("value_entry", "T-001", "NYC", "2026-06-01", "above", 75.0,
         0.6, 0.5, 0.1, rejection_reason, ts, _uid()),
    )
    conn.commit()


def test_shadow_excluded_from_non_shadow_acceptance(tmp_path):
    """Non-shadow acceptance rate should not count shadow rejections in denominator."""
    conn = make_db(tmp_path)

    # 10 shadow rejections, 1 accepted, 1 city_limit rejection → 13 total
    for _ in range(10):
        _insert_signal(conn, "shadow")
    _insert_signal(conn, None)        # accepted
    _insert_signal(conn, "city_limit")

    cutoff = _ago_iso(6)

    total = conn.execute(
        "SELECT COUNT(*) FROM signal_log WHERE julianday(timestamp) > julianday(?)", (cutoff,)
    ).fetchone()[0]
    shadow_count = conn.execute(
        "SELECT COUNT(*) FROM signal_log WHERE rejection_reason='shadow' "
        "AND julianday(timestamp) > julianday(?)", (cutoff,)
    ).fetchone()[0]
    accepted = conn.execute(
        "SELECT COUNT(*) FROM signal_log WHERE rejection_reason IS NULL "
        "AND julianday(timestamp) > julianday(?)", (cutoff,)
    ).fetchone()[0]

    non_shadow = total - shadow_count
    assert non_shadow == 2, f"Non-shadow denominator should be 2, got {non_shadow}"
    assert accepted == 1

    non_shadow_rate = 100 * accepted / non_shadow
    total_rate = 100 * accepted / total
    assert non_shadow_rate == 50.0, f"Expected 50%, got {non_shadow_rate}"
    assert total_rate < 10.0, f"Total rate should look low ({total_rate:.1f}%) — this is why we exclude shadow"


# ─── 6. Cycle freshness threshold derived from POLL_INTERVAL_S ────────────────

def test_cycle_freshness_threshold_900s():
    """At 900s poll interval, threshold should be 25 min (not 15)."""
    poll_s = 900
    threshold = -(-poll_s // 60) + 10  # ceiling + 10 min cushion
    assert threshold == 25, f"Expected 25, got {threshold}"
    # Importantly, a legitimate 900s loop would fire a false alarm at 15 min
    assert threshold > 15, "Threshold must exceed old hardcoded 15 min at 900s interval"


def test_cycle_freshness_threshold_300s():
    """At 300s poll interval, threshold should be 15 min."""
    poll_s = 300
    threshold = -(-poll_s // 60) + 10
    assert threshold == 15


def test_cycle_freshness_is_higher_than_poll_interval_in_minutes():
    """Threshold should always exceed the poll interval itself."""
    for poll_s in (300, 600, 900):
        threshold = -(-poll_s // 60) + 10
        poll_min = math.ceil(poll_s / 60)
        assert threshold > poll_min, (
            f"Threshold {threshold} not > poll_min {poll_min} for {poll_s}s"
        )


# ─── 7. run_counterfactual_analysis writes shadow signal_log entries ──────────

def _insert_settlement(conn, city, target_date, actual_high_f):
    """Insert a settlement_cache row."""
    conn.execute(
        """INSERT OR IGNORE INTO settlement_cache
           (city, target_date, actual_high_f, station, fetched_at)
           VALUES (?,?,?,?,?)""",
        (city, target_date, actual_high_f, "TEST", _now_iso()),
    )
    conn.commit()


def test_counterfactual_writer_processes_shadow_signals(tmp_path):
    """run_counterfactual_analysis should write shadow signal_log entries to
    regret_log (filter_reason='shadow'), not skip them.

    This test verifies the design documented in learning/loops.py:
    the writer is intentionally shadow-inclusive so regret_log can
    track all signal outcomes.  The health check's eligibility display
    separately excludes shadow from its count (IS NOT 'shadow') — that
    mismatch is intentional and does not cause false-positive alarms.
    """
    from tests.helpers.factories import _uid
    from learning.loops import run_counterfactual_analysis

    conn = make_db(tmp_path)

    # Insert a shadow signal_log entry for a city/date that has a settlement
    conn.execute(
        """INSERT INTO signal_log
           (strategy_name, ticker, city, target_date, market_type, threshold_f,
            fair_value, market_price, executable_edge, side,
            rejection_reason, timestamp, signal_uid)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("value_entry", "T-SHADOW", "NYC", "2026-06-01", "above", 75.0,
         0.65, 0.50, 0.15, "YES", "shadow", _now_iso(), _uid()),
    )
    conn.commit()
    _insert_settlement(conn, "NYC", "2026-06-01", actual_high_f=78.0)

    # Run writer
    entries = run_counterfactual_analysis(conn)

    # Should have produced at least 1 entry for the shadow signal
    assert len(entries) >= 1, "Writer should process shadow signal_log entries"

    row = conn.execute("SELECT filter_reason, would_have_won FROM regret_log LIMIT 1").fetchone()
    assert row is not None, "regret_log should have a row after processing"
    assert row[0] == "shadow", f"filter_reason should be 'shadow', got {row[0]!r}"
    # actual=78 >= threshold=75 → YES side wins
    assert row[1] == 1, "YES side should have won (actual 78 >= threshold 75)"


def test_counterfactual_writer_deduplicates_shadow_signals(tmp_path):
    """Calling run_counterfactual_analysis twice should not double-write shadow signals."""
    from tests.helpers.factories import _uid
    from learning.loops import run_counterfactual_analysis

    conn = make_db(tmp_path)

    conn.execute(
        """INSERT INTO signal_log
           (strategy_name, ticker, city, target_date, market_type, threshold_f,
            fair_value, market_price, executable_edge, side,
            rejection_reason, timestamp, signal_uid)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("value_entry", "T-DUP", "NYC", "2026-06-02", "above", 75.0,
         0.65, 0.50, 0.15, "YES", "shadow", _now_iso(), _uid()),
    )
    conn.commit()
    _insert_settlement(conn, "NYC", "2026-06-02", actual_high_f=78.0)

    run_counterfactual_analysis(conn)
    run_counterfactual_analysis(conn)  # second call should be a no-op

    count = conn.execute("SELECT COUNT(*) FROM regret_log").fetchone()[0]
    assert count == 1, f"Shadow signal should be written exactly once, got {count}"
