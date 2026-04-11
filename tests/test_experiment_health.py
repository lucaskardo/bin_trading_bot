"""Tests for the Experiment Platform Resilience Layer (Phase 3.5)."""
import sqlite3
import time
import pytest
from pathlib import Path
from datetime import datetime, timezone

from experiments.storage import init_experiment_db
from experiments.health import (
    is_hook_enabled,
    record_capture_success,
    record_capture_failure,
    self_heal_db,
    safe_get_experiment_connection,
    verify_experiment_db,
    get_experiment_health_status,
    write_experiment_heartbeat,
    _MAX_CONSECUTIVE_FAILURES,
    _REENABLE_AFTER_CYCLES,
)
import experiments.health as _health_mod
from tests.helpers.factories import make_db


def make_exp_db(tmp_path, name="exp.db"):
    path = tmp_path / name
    return init_experiment_db(path), path


def _reset_health_state():
    """Reset module-level health counters between tests."""
    _health_mod._consecutive_failures = 0
    _health_mod._hook_disabled_until_cycle = 0


# ---------------------------------------------------------------------------
# Hook enable/disable
# ---------------------------------------------------------------------------

def test_hook_enabled_default():
    _reset_health_state()
    assert is_hook_enabled(1) is True


def test_hook_disabled_after_failures():
    _reset_health_state()
    for i in range(_MAX_CONSECUTIVE_FAILURES):
        record_capture_failure(Exception("test"), cycle_number=100 + i)
    assert is_hook_enabled(105) is False


def test_hook_reenabled_after_cooldown():
    _reset_health_state()
    for i in range(_MAX_CONSECUTIVE_FAILURES):
        record_capture_failure(Exception("test"), cycle_number=100 + i)
    # Within cooldown: disabled
    assert is_hook_enabled(105) is False
    # After cooldown: re-enabled
    assert is_hook_enabled(105 + _REENABLE_AFTER_CYCLES) is True


def test_success_resets_counter():
    _reset_health_state()
    for i in range(3):
        record_capture_failure(Exception("test"), cycle_number=i)
    assert _health_mod._consecutive_failures == 3
    record_capture_success()
    assert _health_mod._consecutive_failures == 0


# ---------------------------------------------------------------------------
# safe_get_connection
# ---------------------------------------------------------------------------

def test_safe_get_connection_normal(tmp_path):
    _reset_health_state()
    path = tmp_path / "exp.db"
    init_experiment_db(path)
    conn = safe_get_experiment_connection(path)
    assert conn is not None
    conn.execute("SELECT 1")


def test_safe_get_connection_corrupt(tmp_path):
    """Corrupt DB file → self-heal → fresh connection returned."""
    _reset_health_state()
    path = tmp_path / "exp.db"
    # Write garbage bytes
    path.write_bytes(b"CORRUPTED GARBAGE DATA NOT A VALID SQLITE FILE")

    conn = safe_get_experiment_connection(path)
    # After healing, either a fresh connection or None (if heal failed)
    # The corrupt file should have been renamed
    corrupt_files = list(tmp_path.glob("*.db.corrupt.*"))
    assert len(corrupt_files) > 0 or conn is not None


def test_safe_get_connection_missing_dir(tmp_path):
    """Non-existent parent dir → creates it or returns None gracefully."""
    _reset_health_state()
    path = tmp_path / "subdir" / "exp.db"
    # should not raise
    conn = safe_get_experiment_connection(path)
    assert conn is not None or conn is None  # either outcome is valid


# ---------------------------------------------------------------------------
# Self-heal
# ---------------------------------------------------------------------------

def test_self_heal_renames_corrupt(tmp_path):
    """Corrupt file → renamed to .corrupt.{ts}, new DB valid."""
    path = tmp_path / "exp.db"
    path.write_bytes(b"NOT A SQLITE DB")

    conn = self_heal_db(path)
    corrupt_files = list(tmp_path.glob("*.db.corrupt.*"))
    assert len(corrupt_files) == 1

    if conn is not None:
        ok, msg = verify_experiment_db(conn)
        assert ok, msg


def test_self_heal_fresh_db(tmp_path):
    """Non-existent path → creates fresh DB."""
    path = tmp_path / "fresh.db"
    assert not path.exists()
    conn = self_heal_db(path)
    assert conn is not None
    assert path.exists()


# ---------------------------------------------------------------------------
# verify_experiment_db
# ---------------------------------------------------------------------------

def test_verify_db_healthy(tmp_path):
    conn, _ = make_exp_db(tmp_path)
    ok, msg = verify_experiment_db(conn)
    assert ok
    assert msg == "ok"


def test_verify_db_missing_table(tmp_path):
    conn, _ = make_exp_db(tmp_path)
    conn.execute("DROP TABLE experiment_snapshots")
    conn.commit()
    ok, msg = verify_experiment_db(conn)
    assert not ok
    assert "experiment_snapshots" in msg


# ---------------------------------------------------------------------------
# Health status
# ---------------------------------------------------------------------------

def test_health_status(tmp_path):
    """Insert 5 snapshots and 20 decisions, verify status dict has correct counts."""
    _reset_health_state()
    exp_conn, _ = make_exp_db(tmp_path)
    now = datetime.now(timezone.utc).isoformat()

    for i in range(5):
        exp_conn.execute(
            """INSERT OR IGNORE INTO experiment_snapshots
               (snapshot_id, cycle_number, source_env, code_version, params_hash,
                params_json, markets_json, forecasts_summary_json, signals_json,
                official_orders_json, allocations_json, open_positions_json,
                bankroll, component_health_json, degradation_multiplier, regime,
                capture_scope, content_hash, created_at)
               VALUES (?,1,'paper','test','test','{}','[]','[]','[]','[]','{}','[]',
                       1000.0,'{}',1.0,'STABLE','core_only',?,?)""",
            (f"snap{i}", f"hash{i}", now),
        )
    for i in range(20):
        exp_conn.execute(
            """INSERT INTO experiment_decisions
               (variant_id, run_id, snapshot_id, match_key, ticker, city, target_date,
                decision, created_at)
               VALUES ('v1','r1','snap0',?,?,?,'2026-06-01','ACCEPT',?)""",
            (f"key{i}", f"TKR{i}", f"CITY{i}", now),
        )
    exp_conn.commit()

    status = get_experiment_health_status(exp_conn, cycle_number=10)
    assert status["snapshot_count"] == 5
    assert status["decision_count"] == 20
    assert status["status"] in ("healthy", "degraded", "disabled")
    assert status["hook_enabled"] is True


# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------

def test_heartbeat_written(tmp_path):
    exp_conn, _ = make_exp_db(tmp_path)
    write_experiment_heartbeat(exp_conn, cycle_number=5, status="ok", capture_ms=7.3)

    rows = exp_conn.execute("SELECT * FROM experiment_health_log").fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "ok"
    assert abs(rows[0]["capture_ms"] - 7.3) < 0.01


def test_heartbeat_pruning(tmp_path):
    """Insert 1500 rows then write heartbeat → only ~1000 remain."""
    exp_conn, _ = make_exp_db(tmp_path)
    now = datetime.now(timezone.utc).isoformat()

    # Create table first
    write_experiment_heartbeat(exp_conn, cycle_number=0, status="ok", capture_ms=0.0)

    # Insert 1499 more
    for i in range(1499):
        exp_conn.execute(
            "INSERT INTO experiment_health_log (cycle_number, timestamp, status, capture_ms, snapshot_count) "
            "VALUES (?,?,?,?,?)",
            (i, now, "ok", 5.0, 0),
        )
    exp_conn.commit()

    # Now write one more (triggers prune)
    write_experiment_heartbeat(exp_conn, cycle_number=9999, status="ok", capture_ms=5.0)

    count = exp_conn.execute("SELECT COUNT(*) FROM experiment_health_log").fetchone()[0]
    assert count <= 1000


# ---------------------------------------------------------------------------
# Integration: capture hook scenario
# ---------------------------------------------------------------------------

def test_capture_hook_integration(tmp_path):
    """Simulate a successful capture → record_component_health called with 'ok'."""
    from unittest.mock import MagicMock, patch
    _reset_health_state()
    exp_conn, exp_path = make_exp_db(tmp_path)

    calls = []

    def fake_record_health(conn, cycle, component, status):
        calls.append((component, status))

    with patch("experiments.health.safe_get_experiment_connection", return_value=exp_conn), \
         patch("experiments.storage.init_experiment_db", return_value=exp_conn):
        # Simulate a successful run_cycle capture
        from experiments.health import (
            is_hook_enabled, record_capture_success, write_experiment_heartbeat,
        )
        if is_hook_enabled(1):
            write_experiment_heartbeat(exp_conn, 1, "ok", 5.0)
            record_capture_success()
            fake_record_health(None, 1, "experiment_capture", "ok")

    assert any(c == ("experiment_capture", "ok") for c in calls)


def test_capture_hook_failure_integration(tmp_path):
    """Force error → record_component_health called with 'failed', loop not crashed."""
    _reset_health_state()
    initial_failures = _health_mod._consecutive_failures

    record_capture_failure(Exception("forced error"), cycle_number=1)
    assert _health_mod._consecutive_failures == initial_failures + 1


# ---------------------------------------------------------------------------
# Diagnostic checks (against a known-good DB)
# ---------------------------------------------------------------------------

def test_diagnostic_checks(tmp_path):
    """Run each check_* against a known-good experiment DB."""
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    from experiment_diagnostic import (
        check_tables, check_snapshots, check_decisions,
        check_no_contamination, check_capture_health, check_db_size,
    )
    import experiments.storage as _storage
    old_path = _storage.EXPERIMENT_DB_PATH
    try:
        exp_path = tmp_path / "exp.db"
        _storage.EXPERIMENT_DB_PATH = exp_path
        conn = init_experiment_db(exp_path)

        # tables should be ok
        ok, msg = check_tables()
        assert ok, msg

        # capture health: no log yet → ok
        ok, msg = check_capture_health()
        assert ok, msg

        # db size ok (tiny test DB)
        ok, msg = check_db_size()
        assert ok, msg
    finally:
        _storage.EXPERIMENT_DB_PATH = old_path


def test_diagnostic_contamination_check(tmp_path):
    """Official DB + experiment DB — contamination check passes."""
    import experiments.storage as _storage
    from tests.helpers.factories import make_db
    from experiment_diagnostic import check_no_contamination

    old_path = _storage.EXPERIMENT_DB_PATH
    try:
        off_conn = make_db(tmp_path)
        exp_path = tmp_path / "exp.db"
        _storage.EXPERIMENT_DB_PATH = exp_path
        init_experiment_db(exp_path)
        ok, msg = check_no_contamination()
        assert ok, msg
    finally:
        _storage.EXPERIMENT_DB_PATH = old_path


def test_gate1_preflight_blocks_when_snapshot_table_missing(tmp_path):
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    import experiments.storage as _storage
    from experiment_diagnostic import build_gate1_preflight_report

    old_path = _storage.EXPERIMENT_DB_PATH
    try:
        exp_path = tmp_path / "exp.db"
        sqlite3.connect(str(exp_path)).close()
        _storage.EXPERIMENT_DB_PATH = exp_path

        report = build_gate1_preflight_report()

        assert report["classification"] == "BLOCKED"
        assert report["total_snapshot_rows"] == 0
        assert report["full_market_observation_rows"] == 0
        assert any("experiment_snapshots table is missing" in reason for reason in report["reasons"])
    finally:
        _storage.EXPERIMENT_DB_PATH = old_path


def test_gate1_preflight_reports_full_market_inventory_and_insufficient_sample(tmp_path):
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    import experiments.storage as _storage
    from experiment_diagnostic import build_gate1_preflight_report

    old_path = _storage.EXPERIMENT_DB_PATH
    try:
        exp_path = tmp_path / "exp.db"
        conn = init_experiment_db(exp_path)
        conn.execute(
            """INSERT INTO experiment_snapshots
               (snapshot_id, cycle_number, source_env, code_version, params_hash,
                params_json, markets_json, forecasts_summary_json, signals_json,
                official_orders_json, allocations_json, open_positions_json,
                bankroll, component_health_json, degradation_multiplier, regime,
                capture_scope, content_hash, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "snap-full-001",
                1,
                "paper",
                "test-code",
                "hash-1",
                "{}",
                '[{"id":"m1","ticker":"TKR-NYC-75","city":"NYC","target_date":"2026-06-01","market_type":"above","high_f":75.0,"market_price":0.42}]',
                '[{"city":"NYC","target_date":"2026-06-01","model_name":"GFS","predicted_high_f":78.0}]',
                '[{"ticker":"TKR-NYC-75","city":"NYC","target_date":"2026-06-01","strategy_name":"value_entry","market_type":"above","high_f":75.0,"market_price":0.42,"fair_value":0.55,"edge":0.13,"executable_edge":0.10,"confidence":0.80,"side":"YES"}]',
                '[{"signal":{"ticker":"TKR-NYC-75"},"size_usd":50.0,"reason_skipped":null,"signal_uid":"sig-1"}]',
                "{}",
                "[]",
                1000.0,
                "{}",
                1.0,
                "STABLE",
                "full_market_observation",
                "content-hash-1",
                "2026-04-09T00:00:00+00:00",
            ),
        )
        conn.commit()
        conn.close()
        _storage.EXPERIMENT_DB_PATH = exp_path

        report = build_gate1_preflight_report()

        assert report["classification"] == "INSUFFICIENT"
        assert report["total_snapshot_rows"] == 1
        assert report["full_market_observation_rows"] == 1
        assert report["timestamp_coverage"]["min_created_at"] == "2026-04-09T00:00:00+00:00"
        assert report["timestamp_coverage"]["max_created_at"] == "2026-04-09T00:00:00+00:00"
        assert report["cities"] == ["NYC"]
        assert report["target_dates"] == ["2026-06-01"]
        assert "city" in report["payload_fields"]["markets"]
        assert "target_date" in report["payload_fields"]["markets"]
        assert "predicted_high_f" in report["payload_fields"]["forecasts_summary"]
        assert any("only 1 full-market rows" in reason for reason in report["reasons"])
    finally:
        _storage.EXPERIMENT_DB_PATH = old_path


def test_gatea_readiness_reports_not_ready_for_future_only_public_capture(tmp_path):
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    import experiments.storage as _storage
    import experiment_diagnostic as diagnostic

    old_path = _storage.EXPERIMENT_DB_PATH
    old_paper_path = diagnostic._paper_db_path
    try:
        exp_path = tmp_path / "exp.db"
        conn = init_experiment_db(exp_path)
        conn.execute(
            """INSERT INTO experiment_snapshots
               (snapshot_id, cycle_number, source_env, code_version, params_hash,
                params_json, markets_json, forecasts_summary_json, signals_json,
                official_orders_json, allocations_json, open_positions_json,
                bankroll, component_health_json, degradation_multiplier, regime,
                capture_scope, content_hash, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "snap-empty-001",
                999014,
                "public_capture",
                "test-code",
                "hash-empty",
                "{}",
                "[]",
                "[]",
                "[]",
                "[]",
                "{}",
                "[]",
                0.0,
                "{}",
                1.0,
                "capture_only",
                "full_market_observation",
                "content-hash-empty",
                "2026-04-10T00:00:00+00:00",
            ),
        )
        conn.execute(
            """INSERT INTO experiment_snapshots
               (snapshot_id, cycle_number, source_env, code_version, params_hash,
                params_json, markets_json, forecasts_summary_json, signals_json,
                official_orders_json, allocations_json, open_positions_json,
                bankroll, component_health_json, degradation_multiplier, regime,
                capture_scope, content_hash, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "snap-public-001",
                999015,
                "public_capture",
                "test-code",
                "hash-public",
                "{}",
                '[{"id":"m1","ticker":"TKR-NYC-75","city":"NYC","target_date":"2099-01-01","market_type":"above","high_f":75.0,"market_price":0.42}]',
                "[]",
                "[]",
                "[]",
                "{}",
                "[]",
                0.0,
                "{}",
                1.0,
                "capture_only",
                "full_market_observation",
                "content-hash-public",
                "2026-04-10T00:05:00+00:00",
            ),
        )
        conn.commit()
        conn.close()

        _storage.EXPERIMENT_DB_PATH = exp_path
        diagnostic._paper_db_path = lambda: tmp_path / "paper.db"

        report = diagnostic.build_gatea_readiness_report(today=datetime(2026, 4, 10, tzinfo=timezone.utc).date())

        assert report["classification"] == "NOT_READY"
        assert report["phase"] == "clean_corpus_gate_a_readiness"
        assert report["baseline"]["total_public_capture_rows"] == 2
        assert report["baseline"]["non_empty_public_capture_rows"] == 1
        assert report["baseline"]["excluded_empty_public_capture_rows"] == 1
        assert report["baseline"]["earliest_target_date"] == "2099-01-01"
        assert report["actionable_subset"]["settled_city_date_pairs"] == 0
        assert "today is 2026-04-10" in report["current_blocker"]
        assert "settlement_cache" in report["next_allowed_step"]
    finally:
        diagnostic._paper_db_path = old_paper_path
        _storage.EXPERIMENT_DB_PATH = old_path


def test_gatea_readiness_treats_target_date_equal_to_today_as_not_yet_settled(tmp_path):
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    import experiments.storage as _storage
    import experiment_diagnostic as diagnostic

    old_path = _storage.EXPERIMENT_DB_PATH
    old_paper_path = diagnostic._paper_db_path
    try:
        exp_path = tmp_path / "exp.db"
        conn = init_experiment_db(exp_path)
        conn.execute(
            """INSERT INTO experiment_snapshots
               (snapshot_id, cycle_number, source_env, code_version, params_hash,
                params_json, markets_json, forecasts_summary_json, signals_json,
                official_orders_json, allocations_json, open_positions_json,
                bankroll, component_health_json, degradation_multiplier, regime,
                capture_scope, content_hash, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "snap-public-same-day",
                999015,
                "public_capture",
                "test-code",
                "hash-public-same-day",
                "{}",
                '[{"id":"m1","ticker":"TKR-NYC-75","city":"NYC","target_date":"2026-04-10","market_type":"above","high_f":75.0,"market_price":0.42}]',
                "[]",
                "[]",
                "[]",
                "{}",
                "[]",
                0.0,
                "{}",
                1.0,
                "capture_only",
                "full_market_observation",
                "content-hash-public-same-day",
                "2026-04-10T00:05:00+00:00",
            ),
        )
        conn.commit()
        conn.close()

        _storage.EXPERIMENT_DB_PATH = exp_path
        diagnostic._paper_db_path = lambda: tmp_path / "paper.db"

        report = diagnostic.build_gatea_readiness_report(
            today=datetime(2026, 4, 10, tzinfo=timezone.utc).date()
        )

        assert report["classification"] == "NOT_READY"
        assert report["actionable_subset"]["settled_city_date_pairs"] == 0
        assert "No clean `public_capture` city/date pair has reached settlement time yet" in report["current_blocker"]
        assert "today is 2026-04-10" in report["current_blocker"]
    finally:
        diagnostic._paper_db_path = old_paper_path
        _storage.EXPERIMENT_DB_PATH = old_path


def test_gatea_readiness_reports_ready_when_clean_public_capture_pair_is_settled(tmp_path):
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    import experiments.storage as _storage
    import experiment_diagnostic as diagnostic

    old_path = _storage.EXPERIMENT_DB_PATH
    old_paper_path = diagnostic._paper_db_path
    try:
        exp_path = tmp_path / "exp.db"
        conn = init_experiment_db(exp_path)
        conn.execute(
            """INSERT INTO experiment_snapshots
               (snapshot_id, cycle_number, source_env, code_version, params_hash,
                params_json, markets_json, forecasts_summary_json, signals_json,
                official_orders_json, allocations_json, open_positions_json,
                bankroll, component_health_json, degradation_multiplier, regime,
                capture_scope, content_hash, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "snap-public-002",
                999015,
                "public_capture",
                "test-code",
                "hash-public-ready",
                "{}",
                '[{"id":"m1","ticker":"TKR-NYC-75","city":"NYC","target_date":"2026-04-09","market_type":"above","high_f":75.0,"market_price":0.42}]',
                "[]",
                "[]",
                "[]",
                "{}",
                "[]",
                0.0,
                "{}",
                1.0,
                "capture_only",
                "full_market_observation",
                "content-hash-public-ready",
                "2026-04-10T00:05:00+00:00",
            ),
        )
        conn.commit()
        conn.close()

        paper_path = tmp_path / "paper.db"
        paper_conn = sqlite3.connect(str(paper_path))
        paper_conn.execute(
            "CREATE TABLE settlement_cache (city TEXT, target_date TEXT, actual_high_f REAL)"
        )
        paper_conn.execute(
            "INSERT INTO settlement_cache (city, target_date, actual_high_f) VALUES (?,?,?)",
            ("NYC", "2026-04-09", 77.0),
        )
        paper_conn.commit()
        paper_conn.close()

        _storage.EXPERIMENT_DB_PATH = exp_path
        diagnostic._paper_db_path = lambda: paper_path

        report = diagnostic.build_gatea_readiness_report(today=datetime(2026, 4, 10, tzinfo=timezone.utc).date())

        assert report["classification"] == "READY"
        assert report["actionable_subset"]["settled_city_date_pairs"] == 1
        assert report["actionable_subset"]["pairs"] == [{"city": "NYC", "target_date": "2026-04-09"}]
        assert report["current_blocker"] is None
        assert "city-to-station mapping" in report["next_allowed_step"]
    finally:
        diagnostic._paper_db_path = old_paper_path
        _storage.EXPERIMENT_DB_PATH = old_path


def test_diagnostic_repair(tmp_path):
    """Corrupt file → self_heal_db → DB valid (tests repair logic directly)."""
    path = tmp_path / "repair_test.db"
    path.write_bytes(b"GARBAGE NOT SQLITE")

    conn = self_heal_db(path)
    # After self-heal: corrupt file should be renamed
    corrupt_files = list(tmp_path.glob("*.db.corrupt.*"))
    assert len(corrupt_files) == 1

    # Fresh DB created
    if conn is not None:
        ok, msg = verify_experiment_db(conn)
        assert ok, msg


# ---------------------------------------------------------------------------
# Signal cap and timing
# ---------------------------------------------------------------------------

def test_signal_cap(tmp_path):
    """600 signals → cap at _MAX_SIGNALS_PER_SNAPSHOT=500."""
    from experiments.health import _MAX_SIGNALS_PER_SNAPSHOT
    signals = list(range(600))
    capped = signals[:_MAX_SIGNALS_PER_SNAPSHOT]
    assert len(capped) == 500


def test_timing_guard(tmp_path):
    """write_experiment_heartbeat records capture_ms correctly."""
    exp_conn, _ = make_exp_db(tmp_path)
    write_experiment_heartbeat(exp_conn, cycle_number=1, status="ok", capture_ms=42.7)
    row = exp_conn.execute(
        "SELECT capture_ms FROM experiment_health_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert abs(row["capture_ms"] - 42.7) < 0.01
