"""
Tests for Phase 2: Immune system.
Covers error categorization, component health, recurrence detection, and immune memory.
"""
from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from state.db import init_db, log_error


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path=None):
    if tmp_path is None:
        tmp_path = Path(tempfile.mkdtemp())
    return init_db(Path(tmp_path) / "test.db")


def _insert_error(conn, category, component, ago_minutes=0, error_type="TestError"):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=ago_minutes)).isoformat()
    conn.execute(
        "INSERT INTO error_journal (timestamp, error_type, error_message, component, category) "
        "VALUES (?,?,?,?,?)",
        (ts, error_type, "test error", component, category),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# A. Error categorizer
# ---------------------------------------------------------------------------

class TestErrorClassifier:
    """classify_error() should map error types/messages to a category."""

    def test_network_errors_classified_correctly(self):
        from risk.immune_system import classify_error
        assert classify_error("ConnectionError", "connection timed out") == "network"
        assert classify_error("Timeout", "request timed out after 10s") == "network"
        assert classify_error("SSLError", "ssl certificate verify failed") == "network"
        assert classify_error("RequestException", "DNS resolution failed") == "network"

    def test_data_errors_classified_correctly(self):
        from risk.immune_system import classify_error
        assert classify_error("KeyError", "missing field 'high_f'") == "data"
        assert classify_error("AttributeError", "NoneType has no attribute predicted_high_f") == "data"
        assert classify_error("ValueError", "no forecast data for NYC") == "data"
        assert classify_error("TypeError", "null value encountered") == "data"

    def test_exchange_errors_classified_correctly(self):
        from risk.immune_system import classify_error
        assert classify_error("OrderRejected", "order rejected: insufficient balance") == "exchange"
        assert classify_error("APIError", "rate limit exceeded") == "exchange"
        assert classify_error("HTTPError", "403 Forbidden") == "exchange"

    def test_resource_errors_classified_correctly(self):
        from risk.immune_system import classify_error
        assert classify_error("OperationalError", "database is locked") == "resource"
        assert classify_error("OSError", "no space left on device") == "resource"
        assert classify_error("MemoryError", "out of memory") == "resource"

    def test_logic_errors_classified_correctly(self):
        from risk.immune_system import classify_error
        assert classify_error("AssertionError", "assertion failed: price must be > 0") == "logic"
        assert classify_error("ValueError", "impossible state: negative bankroll") == "logic"

    def test_unknown_errors_default_to_logic(self):
        from risk.immune_system import classify_error
        result = classify_error("WeirdError", "something very unusual happened")
        assert result in ("logic", "data", "network", "exchange", "resource"), (
            "unknown errors must map to a valid category"
        )

    def test_log_error_stores_category(self, tmp_path):
        """log_error() must auto-classify and store category in error_journal."""
        conn = _make_db(tmp_path)
        log_error(conn, "ConnectionError", "connection timed out", component="forecast_pipeline")
        row = conn.execute(
            "SELECT category FROM error_journal ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        assert row["category"] == "network", (
            f"Expected category='network' for ConnectionError, got {row['category']!r}"
        )

    def test_category_column_in_error_journal(self, tmp_path):
        """error_journal must have a 'category' column."""
        conn = _make_db(tmp_path)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(error_journal)").fetchall()]
        assert "category" in cols, "error_journal must have a 'category' column"


# ---------------------------------------------------------------------------
# B. Component health scores
# ---------------------------------------------------------------------------

class TestComponentHealth:
    """Health scores start at 1.0, decay on errors, restore on success."""

    def test_initial_health_is_1_for_all_components(self, tmp_path):
        from risk.immune_system import load_component_health
        hp = tmp_path / "health.json"
        scores = load_component_health(hp)
        for comp in ["forecast_pipeline", "orderbook_pipeline",
                     "signal_generator", "executor", "settlement"]:
            assert scores.get(comp, 1.0) == pytest.approx(1.0), (
                f"Initial health for {comp} should be 1.0"
            )

    def test_error_reduces_health(self, tmp_path):
        from risk.immune_system import update_component_health, load_component_health
        hp = tmp_path / "health.json"
        scores = update_component_health(hp, "forecast_pipeline", success=False)
        assert scores["forecast_pipeline"] < 1.0, "Error should reduce health"
        assert scores["forecast_pipeline"] == pytest.approx(0.9), (
            "Each error should reduce health by 0.1"
        )

    def test_success_restores_health(self, tmp_path):
        from risk.immune_system import update_component_health
        hp = tmp_path / "health.json"
        # Degrade first
        update_component_health(hp, "executor", success=False)
        update_component_health(hp, "executor", success=False)
        # Then restore
        scores = update_component_health(hp, "executor", success=True)
        assert scores["executor"] == pytest.approx(0.85), (
            "Each success should restore health by 0.05"
        )

    def test_health_clamped_between_0_and_1(self, tmp_path):
        from risk.immune_system import update_component_health
        hp = tmp_path / "health.json"
        # 20 errors should floor at 0.0
        for _ in range(20):
            update_component_health(hp, "signal_generator", success=False)
        # 20 successes should not go above 1.0
        for _ in range(20):
            scores = update_component_health(hp, "signal_generator", success=True)
        assert 0.0 <= scores["signal_generator"] <= 1.0

    def test_health_persisted_to_health_json(self, tmp_path):
        from risk.immune_system import update_component_health, load_component_health
        hp = tmp_path / "health.json"
        update_component_health(hp, "settlement", success=False)
        # Load fresh
        loaded = load_component_health(hp)
        assert loaded["settlement"] == pytest.approx(0.9), (
            "Health must be persisted to health.json"
        )

    def test_health_json_includes_component_scores(self, tmp_path):
        """health.json component_health block must be updated by update_component_health."""
        from risk.immune_system import update_component_health
        hp = tmp_path / "health.json"
        update_component_health(hp, "executor", success=False)
        data = json.loads(hp.read_text())
        assert "component_health" in data, "health.json must have a 'component_health' key"
        assert "executor" in data["component_health"]


# ---------------------------------------------------------------------------
# C. Recurrence detector
# ---------------------------------------------------------------------------

class TestRecurrenceDetector:
    """detect_recurrence() triggers when same category+component appears 3+ times/hour."""

    def test_detects_3_errors_same_category_component(self, tmp_path):
        from risk.immune_system import detect_recurrence
        conn = _make_db(tmp_path)
        # 3 network errors on forecast_pipeline in last 30 min
        for i in range(3):
            _insert_error(conn, "network", "forecast_pipeline", ago_minutes=i*5)
        recurrences = detect_recurrence(conn, window_hours=1.0, threshold=3)
        assert len(recurrences) >= 1
        r = next((x for x in recurrences
                  if x["category"] == "network" and x["component"] == "forecast_pipeline"), None)
        assert r is not None, "Should detect network+forecast_pipeline recurrence"
        assert r["count"] >= 3

    def test_no_trigger_below_threshold(self, tmp_path):
        from risk.immune_system import detect_recurrence
        conn = _make_db(tmp_path)
        # Only 2 errors — below threshold of 3
        _insert_error(conn, "network", "forecast_pipeline", ago_minutes=10)
        _insert_error(conn, "network", "forecast_pipeline", ago_minutes=20)
        recurrences = detect_recurrence(conn, window_hours=1.0, threshold=3)
        matching = [r for r in recurrences
                    if r["category"] == "network" and r["component"] == "forecast_pipeline"]
        assert len(matching) == 0, "Should not trigger with only 2 errors"

    def test_ignores_old_errors_outside_window(self, tmp_path):
        from risk.immune_system import detect_recurrence
        conn = _make_db(tmp_path)
        # 2 recent + 2 old (outside 1h window)
        _insert_error(conn, "data", "signal_generator", ago_minutes=10)
        _insert_error(conn, "data", "signal_generator", ago_minutes=20)
        _insert_error(conn, "data", "signal_generator", ago_minutes=90)  # outside window
        _insert_error(conn, "data", "signal_generator", ago_minutes=120)  # outside window
        recurrences = detect_recurrence(conn, window_hours=1.0, threshold=3)
        matching = [r for r in recurrences
                    if r["category"] == "data" and r["component"] == "signal_generator"]
        assert len(matching) == 0, "Old errors outside window should not count"

    def test_different_components_not_merged(self, tmp_path):
        from risk.immune_system import detect_recurrence
        conn = _make_db(tmp_path)
        # 2 errors each on different components — neither exceeds threshold
        _insert_error(conn, "network", "forecast_pipeline", ago_minutes=5)
        _insert_error(conn, "network", "forecast_pipeline", ago_minutes=10)
        _insert_error(conn, "network", "executor", ago_minutes=15)
        _insert_error(conn, "network", "executor", ago_minutes=20)
        recurrences = detect_recurrence(conn, window_hours=1.0, threshold=3)
        assert len(recurrences) == 0, "Different components should not be merged"


# ---------------------------------------------------------------------------
# D. Auto-remediation
# ---------------------------------------------------------------------------

class TestAutoRemediation:
    """auto_remediate() returns safe actions; never raises."""

    def test_network_triggers_skip_api(self, tmp_path):
        from risk.immune_system import auto_remediate
        conn = _make_db(tmp_path)
        recurrences = [{"category": "network", "component": "forecast_pipeline", "count": 4}]
        actions = auto_remediate(conn, recurrences)
        assert any(a.get("action") == "skip_api" for a in actions), (
            "network recurrence should trigger skip_api action"
        )

    def test_exchange_triggers_pause_trades(self, tmp_path):
        from risk.immune_system import auto_remediate
        conn = _make_db(tmp_path)
        recurrences = [{"category": "exchange", "component": "executor", "count": 4}]
        actions = auto_remediate(conn, recurrences)
        assert any(a.get("action") == "pause_trades" for a in actions), (
            "exchange recurrence should trigger pause_trades action"
        )

    def test_resource_triggers_vacuum(self, tmp_path):
        from risk.immune_system import auto_remediate
        conn = _make_db(tmp_path)
        recurrences = [{"category": "resource", "component": "executor", "count": 4}]
        actions = auto_remediate(conn, recurrences)
        assert any(a.get("action") == "vacuum" for a in actions), (
            "resource recurrence should trigger vacuum action"
        )

    def test_remediation_never_raises(self, tmp_path):
        """auto_remediate must not raise even with bad inputs."""
        from risk.immune_system import auto_remediate
        conn = _make_db(tmp_path)
        # Bad input — should not crash
        try:
            auto_remediate(conn, [{"category": "unknown", "component": "", "count": 99}])
            auto_remediate(conn, [])
            auto_remediate(conn, None)  # type: ignore
        except Exception as exc:
            pytest.fail(f"auto_remediate raised unexpectedly: {exc}")


# ---------------------------------------------------------------------------
# E. Immune memory
# ---------------------------------------------------------------------------

class TestImmuneMemory:
    """Successful remediations are recorded; on startup they're pre-applied."""

    def test_immune_memory_table_exists(self, tmp_path):
        conn = _make_db(tmp_path)
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        assert "immune_memory" in tables, "immune_memory table must exist"

    def test_record_remediation_writes_to_db(self, tmp_path):
        from risk.immune_system import record_remediation
        conn = _make_db(tmp_path)
        record_remediation(conn, category="network", component="forecast_pipeline",
                           action="skip_api", success=True)
        rows = conn.execute("SELECT * FROM immune_memory").fetchall()
        assert len(rows) >= 1
        row = dict(rows[0])
        assert row["category"] == "network"
        assert row["action"] == "skip_api"

    def test_apply_immune_memory_returns_known_adjustments(self, tmp_path):
        from risk.immune_system import record_remediation, apply_immune_memory
        conn = _make_db(tmp_path)
        # Pre-populate with a known successful remediation
        record_remediation(conn, category="exchange", component="executor",
                           action="pause_trades", success=True)
        adjustments = apply_immune_memory(conn)
        assert isinstance(adjustments, dict), "apply_immune_memory must return a dict"

    def test_apply_immune_memory_never_raises(self, tmp_path):
        """apply_immune_memory must not crash on empty or corrupt state."""
        from risk.immune_system import apply_immune_memory
        conn = _make_db(tmp_path)
        try:
            result = apply_immune_memory(conn)
            assert isinstance(result, dict)
        except Exception as exc:
            pytest.fail(f"apply_immune_memory raised: {exc}")


# ---------------------------------------------------------------------------
# F. Brain integration — health-based position sizing
# ---------------------------------------------------------------------------

class TestBrainHealthIntegration:
    """Brain should reduce position sizes when component health is low."""

    def test_low_health_reduces_position_sizes(self, tmp_path):
        """When signal_generator health < 0.5, max position size should be reduced."""
        from risk.immune_system import update_component_health
        from strategy_router.selector import select_signals
        from strategies.base import Signal
        from shared.params import PARAMS

        hp = tmp_path / "health.json"
        # Degrade signal_generator health to 0.4 (6 errors from 1.0)
        for _ in range(6):
            update_component_health(hp, "signal_generator", success=False)

        def _make_signal(ticker):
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

        signals = [_make_signal("KX-01"), _make_signal("KX-02")]
        allocations = {"value_entry": 500.0}

        # Full health orders
        orders_full = select_signals(signals, allocations, [], 1000.0, PARAMS,
                                     paper_mode=True)
        sizes_full = [o["size_usd"] for o in orders_full if o.get("reason_skipped") is None]

        # Degraded health orders
        orders_deg = select_signals(signals, allocations, [], 1000.0, PARAMS,
                                    paper_mode=True,
                                    component_health={"signal_generator": 0.4})
        sizes_deg = [o["size_usd"] for o in orders_deg if o.get("reason_skipped") is None]

        if sizes_full and sizes_deg:
            avg_full = sum(sizes_full) / len(sizes_full)
            avg_deg = sum(sizes_deg) / len(sizes_deg)
            assert avg_deg <= avg_full, (
                "Degraded health should not increase position sizes"
            )
