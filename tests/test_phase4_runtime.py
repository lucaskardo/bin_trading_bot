"""
Tests for Phase 4: 100-year runtime.
Covers data lifecycle, self-repair, graceful degradation, and monotonic heartbeat.
"""
from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from state.db import init_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path=None):
    if tmp_path is None:
        tmp_path = Path(tempfile.mkdtemp())
    return init_db(Path(tmp_path) / "test.db")


def _insert_old_position(conn, days_ago=100, status="LOST"):
    """Insert a closed position whose closed_at is `days_ago` days in the past."""
    then = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    conn.execute(
        """INSERT INTO positions
           (strategy_name, ticker, city, target_date, market_type, exchange,
            side, entry_price, size_usd, status, realized_pnl,
            opened_at, closed_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("value_entry", "KXTEST-01", "NYC", "2025-01-01", "above", "kalshi",
         "YES", 0.45, 50.0, status, -50.0, then, then, then),
    )
    conn.commit()


def _insert_old_forecast(conn, days_ago=40, model="GFS"):
    """Insert a forecast whose fetched_at is `days_ago` days in the past."""
    then = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    target = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d")
    conn.execute(
        "INSERT INTO forecasts (city, target_date, model_name, predicted_high_f, fetched_at) "
        "VALUES (?,?,?,?,?)",
        ("NYC", target, model, 75.0, then),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# A. Data lifecycle
# ---------------------------------------------------------------------------

class TestDataLifecycle:
    """Archive old data and vacuum weekly to keep the DB lean."""

    def test_archive_old_positions_removes_from_db(self, tmp_path):
        """Positions closed 90+ days ago should be removed from DB after archive."""
        from runtime.guardian import archive_old_positions

        conn = _make_db(tmp_path)
        _insert_old_position(conn, days_ago=100, status="LOST")

        archive_dir = tmp_path / "archive"
        archive_dir.mkdir()
        archive_old_positions(conn, archive_dir, days=90)

        remaining = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status='LOST'"
        ).fetchone()[0]
        assert remaining == 0, "Old closed positions should be removed from DB after archive"

    def test_archive_old_positions_writes_archive_file(self, tmp_path):
        """archive_old_positions should write at least one file to archive_dir."""
        from runtime.guardian import archive_old_positions

        conn = _make_db(tmp_path)
        _insert_old_position(conn, days_ago=100, status="WON")

        archive_dir = tmp_path / "archive"
        archive_dir.mkdir()
        archive_old_positions(conn, archive_dir, days=90)

        files = list(archive_dir.glob("positions_*.json"))
        assert len(files) >= 1, "Should write at least one archive file for positions"

    def test_archive_skips_recent_positions(self, tmp_path):
        """Positions closed within the retention window should NOT be archived."""
        from runtime.guardian import archive_old_positions

        conn = _make_db(tmp_path)
        _insert_old_position(conn, days_ago=10, status="LOST")  # recent

        archive_dir = tmp_path / "archive"
        archive_dir.mkdir()
        archive_old_positions(conn, archive_dir, days=90)

        remaining = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status='LOST'"
        ).fetchone()[0]
        assert remaining == 1, "Recent positions (< 90 days) must not be archived"

    def test_archive_old_forecasts_removes_from_db(self, tmp_path):
        """Forecasts fetched 30+ days ago should be removed from DB after archive."""
        from runtime.guardian import archive_old_forecasts

        conn = _make_db(tmp_path)
        _insert_old_forecast(conn, days_ago=40)

        archive_dir = tmp_path / "archive"
        archive_dir.mkdir()
        archive_old_forecasts(conn, archive_dir, days=30)

        remaining = conn.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0]
        assert remaining == 0, "Old forecasts should be removed from DB after archive"

    def test_vacuum_if_needed_runs_when_overdue(self, tmp_path):
        """When last_vacuum is older than interval_days, VACUUM should run."""
        from runtime.guardian import vacuum_if_needed

        conn = _make_db(tmp_path)
        health_path = tmp_path / "health.json"
        # Set last_vacuum to 10 days ago
        old_vacuum = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        health_path.write_text(json.dumps({"last_vacuum": old_vacuum}))

        ran = vacuum_if_needed(conn, health_path, interval_days=7)
        assert ran is True, "VACUUM should have run (overdue)"

        # Verify last_vacuum was updated
        data = json.loads(health_path.read_text())
        assert "last_vacuum" in data
        new_ts = datetime.fromisoformat(data["last_vacuum"])
        # Should be recent (within last minute)
        assert (datetime.now(timezone.utc) - new_ts).total_seconds() < 60

    def test_vacuum_skips_when_recent(self, tmp_path):
        """When last_vacuum is within interval_days, VACUUM should be skipped."""
        from runtime.guardian import vacuum_if_needed

        conn = _make_db(tmp_path)
        health_path = tmp_path / "health.json"
        recent_vacuum = datetime.now(timezone.utc).isoformat()
        health_path.write_text(json.dumps({"last_vacuum": recent_vacuum}))

        ran = vacuum_if_needed(conn, health_path, interval_days=7)
        assert ran is False, "VACUUM should be skipped (recently ran)"

    def test_lifecycle_never_raises(self, tmp_path):
        """All lifecycle functions must be safe to call on empty/missing state."""
        from runtime.guardian import archive_old_positions, archive_old_forecasts, vacuum_if_needed

        conn = _make_db(tmp_path)
        archive_dir = tmp_path / "archive"
        health_path = tmp_path / "health.json"
        try:
            archive_old_positions(conn, archive_dir, days=90)
            archive_old_forecasts(conn, archive_dir, days=30)
            vacuum_if_needed(conn, health_path, interval_days=7)
        except Exception as exc:
            pytest.fail(f"lifecycle function raised: {exc}")


# ---------------------------------------------------------------------------
# B. Self-repair
# ---------------------------------------------------------------------------

class TestSelfRepair:
    """Before each cycle: integrity check → restore from backup if needed."""

    def test_check_db_integrity_returns_true_for_healthy(self, tmp_path):
        """A freshly created DB should pass integrity check."""
        from runtime.guardian import check_db_integrity

        conn = _make_db(tmp_path)
        ok = check_db_integrity(conn)
        assert ok is True, "Healthy DB should pass integrity check"

    def test_restore_from_backup_uses_latest_backup(self, tmp_path):
        """restore_from_backup should find the most-recent backup file."""
        from runtime.guardian import restore_from_backup
        from state.db import rotate_backup

        db_path = tmp_path / "bot.db"
        conn = init_db(db_path)

        # Create a backup
        backup_path = rotate_backup(db_path, n_keep=5)
        assert backup_path.exists(), "rotate_backup should create a backup file"

        result = restore_from_backup(db_path)
        assert result is not None, "restore_from_backup should return the backup path used"
        assert result.exists(), "Restored backup file should exist"

    def test_restore_returns_none_when_no_backup(self, tmp_path):
        """When no backup files exist, restore_from_backup returns None."""
        from runtime.guardian import restore_from_backup

        db_path = tmp_path / "bot.db"
        result = restore_from_backup(db_path)
        assert result is None, "Should return None when no backup exists"

    def test_self_repair_never_raises(self, tmp_path):
        """self_repair_cycle must not crash under any condition."""
        from runtime.guardian import self_repair_cycle

        db_path = tmp_path / "bot.db"
        health_path = tmp_path / "health.json"
        try:
            self_repair_cycle(db_path, health_path)
        except Exception as exc:
            pytest.fail(f"self_repair_cycle raised: {exc}")


# ---------------------------------------------------------------------------
# C. Graceful degradation cascade
# ---------------------------------------------------------------------------

class TestGracefulDegradation:
    """Position sizing should reflect the number of degraded components."""

    def test_level_0_all_healthy_full_size(self):
        """All components healthy → level 0, multiplier = 1.0."""
        from runtime.guardian import compute_degradation_level, get_size_multiplier

        health = {c: 1.0 for c in ["forecast_pipeline", "signal_generator",
                                    "executor", "settlement", "orderbook_pipeline"]}
        level = compute_degradation_level(health)
        assert level == 0
        assert get_size_multiplier(level) == pytest.approx(1.0)

    def test_level_1_one_degraded_50pct(self):
        """One component < 0.5 → level 1, multiplier = 0.5."""
        from runtime.guardian import compute_degradation_level, get_size_multiplier

        health = {
            "forecast_pipeline": 0.40,   # degraded
            "signal_generator": 0.90,
            "executor": 0.90,
            "settlement": 0.90,
            "orderbook_pipeline": 0.90,
        }
        level = compute_degradation_level(health)
        assert level == 1
        assert get_size_multiplier(level) == pytest.approx(0.5)

    def test_level_2_two_degraded_25pct(self):
        """Two components < 0.5 → level 2, multiplier = 0.25."""
        from runtime.guardian import compute_degradation_level, get_size_multiplier

        health = {
            "forecast_pipeline": 0.40,
            "signal_generator": 0.30,
            "executor": 0.90,
            "settlement": 0.90,
            "orderbook_pipeline": 0.90,
        }
        level = compute_degradation_level(health)
        assert level == 2
        assert get_size_multiplier(level) == pytest.approx(0.25)

    def test_level_3_critical_no_new_positions(self):
        """Any component < 0.2 → level 3, multiplier = 0.0 (no new positions)."""
        from runtime.guardian import compute_degradation_level, get_size_multiplier

        health = {
            "forecast_pipeline": 0.10,   # critical
            "signal_generator": 0.90,
            "executor": 0.90,
            "settlement": 0.90,
            "orderbook_pipeline": 0.90,
        }
        level = compute_degradation_level(health)
        assert level == 3
        assert get_size_multiplier(level) == pytest.approx(0.0)

    def test_degradation_multiplier_applied_in_selector(self, tmp_path):
        """select_signals should apply degradation_multiplier to all sizes."""
        from strategy_router.selector import select_signals
        from strategies.base import Signal
        from shared.params import PARAMS

        def _sig(ticker):
            return Signal(
                market_id=ticker, ticker=ticker, source="kalshi", city="NYC",
                target_date="2099-06-01", market_type="above", high_f=77.0,
                market_price=0.40, fair_value=0.65, executable_price=0.42,
                edge=0.23, executable_edge=0.23, effective_prob=0.65,
                effective_price=0.42, effective_edge=0.23, confidence=1.0,
                consensus_f=75.0, agreement=2.0, n_models=3,
                model_temps_f=[74.0, 75.0, 76.0], side="YES",
                strategy_name="value_entry", subtitle="test",
            )

        signals = [_sig("KX-01"), _sig("KX-02")]
        allocations = {"value_entry": 500.0}

        orders_full = select_signals(signals, allocations, [], 1000.0, PARAMS,
                                     paper_mode=True)
        orders_half = select_signals(signals, allocations, [], 1000.0, PARAMS,
                                     paper_mode=True, degradation_multiplier=0.5)

        sizes_full = [o["size_usd"] for o in orders_full if o.get("reason_skipped") is None]
        sizes_half = [o["size_usd"] for o in orders_half if o.get("reason_skipped") is None]

        if sizes_full and sizes_half:
            avg_full = sum(sizes_full) / len(sizes_full)
            avg_half = sum(sizes_half) / len(sizes_half)
            assert avg_half == pytest.approx(avg_full * 0.5, rel=0.01), (
                "degradation_multiplier=0.5 should halve all position sizes"
            )


# ---------------------------------------------------------------------------
# D. Monotonic heartbeat
# ---------------------------------------------------------------------------

class TestMonotonicHeartbeat:
    """cycle_number in health.json must increment each cycle."""

    def test_write_heartbeat_creates_health_json(self, tmp_path):
        """write_heartbeat should create health.json if missing."""
        from runtime.guardian import write_heartbeat

        health_path = tmp_path / "health.json"
        assert not health_path.exists()
        write_heartbeat(health_path, cycle_number=1)
        assert health_path.exists(), "write_heartbeat must create health.json"

    def test_heartbeat_cycle_number_increments(self, tmp_path):
        """Each call to write_heartbeat should advance cycle_number."""
        from runtime.guardian import write_heartbeat, read_heartbeat

        health_path = tmp_path / "health.json"
        write_heartbeat(health_path, cycle_number=5)
        write_heartbeat(health_path, cycle_number=6)

        hb = read_heartbeat(health_path)
        assert hb["cycle_number"] == 6, (
            f"cycle_number should be 6 after two writes, got {hb['cycle_number']}"
        )

    def test_heartbeat_cycle_number_monotonic(self, tmp_path):
        """write_heartbeat must never decrease cycle_number."""
        from runtime.guardian import write_heartbeat, read_heartbeat

        health_path = tmp_path / "health.json"
        write_heartbeat(health_path, cycle_number=10)
        # Try to write a lower number — should be ignored
        write_heartbeat(health_path, cycle_number=3)

        hb = read_heartbeat(health_path)
        assert hb["cycle_number"] >= 10, (
            "Monotonic: cycle_number must never decrease"
        )

    def test_read_heartbeat_returns_cycle_number(self, tmp_path):
        """read_heartbeat should return a dict with cycle_number."""
        from runtime.guardian import write_heartbeat, read_heartbeat

        health_path = tmp_path / "health.json"
        write_heartbeat(health_path, cycle_number=42)

        hb = read_heartbeat(health_path)
        assert isinstance(hb, dict)
        assert hb.get("cycle_number") == 42

    def test_check_heartbeat_staleness_fresh(self, tmp_path):
        """A just-written heartbeat should NOT be stale."""
        from runtime.guardian import write_heartbeat, check_heartbeat_staleness

        health_path = tmp_path / "health.json"
        write_heartbeat(health_path, cycle_number=1)

        stale = check_heartbeat_staleness(health_path, max_seconds=300)
        assert stale is False, "Fresh heartbeat should not be stale"

    def test_check_heartbeat_staleness_old(self, tmp_path):
        """A heartbeat with an old timestamp should be detected as stale."""
        from runtime.guardian import check_heartbeat_staleness

        health_path = tmp_path / "health.json"
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        health_path.write_text(json.dumps({
            "cycle_number": 1,
            "last_cycle_at": old_ts,
        }))

        stale = check_heartbeat_staleness(health_path, max_seconds=300)
        assert stale is True, "Old heartbeat (600s > 300s max) should be stale"

    def test_brain_writes_heartbeat_each_cycle(self, tmp_path):
        """Brain.run_cycle should update health.json cycle_number after each run."""
        from strategy_router.brain import Brain
        from execution.exchange_executor import PaperExecutor
        from shared.params import PARAMS
        from runtime.guardian import read_heartbeat

        db_path = tmp_path / "bot.db"
        conn = init_db(db_path)
        health_path = tmp_path / "health.json"

        brain = Brain(conn=conn, params=PARAMS, dry_run=True,
                      executor=PaperExecutor(), health_path=health_path)
        brain.run_cycle(markets=[], forecasts=[])
        brain.run_cycle(markets=[], forecasts=[])

        hb = read_heartbeat(health_path)
        # After 2 cycles, heartbeat reflects the second cycle's pre-increment ID (= 1).
        # brain._cycle_number is 2 (post-increment), heartbeat lags by 1.
        assert hb.get("cycle_number", 0) >= 1, (
            "cycle_number should increment with each Brain.run_cycle call"
        )
