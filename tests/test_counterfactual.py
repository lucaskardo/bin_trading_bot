"""
Phase 3 — Counterfactual logging tests.

Verifies that run_counterfactual_analysis() processes signal_log entries
matching settled city/target_date and writes to regret_log with correct
would_have_won values and signal_log_id deduplication.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import pytest

from state.db import init_db


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _db(tmp_path):
    return init_db(tmp_path / "counterfactual.db")


def _past_date(days=3):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def _insert_signal_log(conn, city="NYC", target_date=None, ticker="KXHIGH-NYC-75",
                       rejection_reason="low_edge", fair_value=0.65, market_price=0.40,
                       side="YES", executable_edge=0.20, confidence=0.8,
                       threshold_f=75.0, market_type="above") -> int:
    if target_date is None:
        target_date = _past_date()
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "INSERT INTO signal_log "
        "(timestamp, city, target_date, ticker, market_type, fair_value, market_price, "
        "executable_edge, side, rejection_reason, confidence, threshold_f) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (now, city, target_date, ticker, market_type, fair_value, market_price,
         executable_edge, side, rejection_reason, confidence, threshold_f),
    )
    conn.commit()
    return cur.lastrowid


def _insert_settlement(conn, city="NYC", target_date=None, actual_high_f=80.0):
    if target_date is None:
        target_date = _past_date()
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT OR REPLACE INTO settlement_cache "
        "(city, target_date, actual_high_f, fetched_at, station, source_url) "
        "VALUES (?,?,?,?,?,?)",
        (city, target_date, actual_high_f, now, "TEST", "test"),
    )
    conn.commit()


# ─────────────────────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestCounterfactualAnalysis:
    def test_function_exists(self):
        """run_counterfactual_analysis must exist in learning.loops."""
        from learning.loops import run_counterfactual_analysis
        assert callable(run_counterfactual_analysis)

    def test_regret_log_has_signal_log_id_column(self, tmp_path):
        """regret_log must have signal_log_id column after db init."""
        conn = _db(tmp_path)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(regret_log)").fetchall()}
        assert "signal_log_id" in cols, (
            "regret_log missing signal_log_id column — add via _add_column_if_missing in db.py"
        )

    def test_rejected_signal_that_would_have_won(self, tmp_path):
        """Rejected YES signal where actual > threshold → would_have_won=1."""
        conn = _db(tmp_path)
        target_date = _past_date()
        sig_id = _insert_signal_log(
            conn, city="NYC", target_date=target_date,
            fair_value=0.65, market_price=0.40, side="YES",
            threshold_f=75.0, market_type="above",
        )
        _insert_settlement(conn, city="NYC", target_date=target_date, actual_high_f=80.0)

        from learning.loops import run_counterfactual_analysis
        entries = run_counterfactual_analysis(conn)

        assert len(entries) == 1
        assert entries[0]["would_have_won"] == 1

        row = conn.execute("SELECT * FROM regret_log WHERE signal_log_id=?", (sig_id,)).fetchone()
        assert row is not None
        assert row["would_have_won"] == 1

    def test_rejected_signal_that_would_have_lost(self, tmp_path):
        """Rejected YES signal where actual < threshold → would_have_won=0."""
        conn = _db(tmp_path)
        target_date = _past_date()
        _insert_signal_log(
            conn, city="NYC", target_date=target_date,
            fair_value=0.65, market_price=0.40, side="YES",
            threshold_f=75.0, market_type="above",
        )
        _insert_settlement(conn, city="NYC", target_date=target_date, actual_high_f=70.0)

        from learning.loops import run_counterfactual_analysis
        entries = run_counterfactual_analysis(conn)

        assert len(entries) == 1
        assert entries[0]["would_have_won"] == 0

    def test_no_double_counting(self, tmp_path):
        """Already-processed signal_log entries are not written twice."""
        conn = _db(tmp_path)
        target_date = _past_date()
        _insert_signal_log(conn, city="NYC", target_date=target_date)
        _insert_settlement(conn, city="NYC", target_date=target_date, actual_high_f=80.0)

        from learning.loops import run_counterfactual_analysis
        run_counterfactual_analysis(conn)  # first pass
        run_counterfactual_analysis(conn)  # second pass

        count = conn.execute("SELECT COUNT(*) FROM regret_log").fetchone()[0]
        assert count == 1, f"Expected 1 regret_log entry but got {count} (double-counted)"

    def test_filter_reason_matches_rejection_reason(self, tmp_path):
        """filter_reason in regret_log matches rejection_reason from signal_log."""
        conn = _db(tmp_path)
        target_date = _past_date()
        _insert_signal_log(
            conn, city="NYC", target_date=target_date,
            rejection_reason="min_edge_threshold",
        )
        _insert_settlement(conn, city="NYC", target_date=target_date, actual_high_f=80.0)

        from learning.loops import run_counterfactual_analysis
        run_counterfactual_analysis(conn)

        row = conn.execute("SELECT filter_reason FROM regret_log").fetchone()
        assert row["filter_reason"] == "min_edge_threshold"

    def test_unsettled_signal_not_processed(self, tmp_path):
        """Signal for unsettled city/date is not written to regret_log."""
        conn = _db(tmp_path)
        _insert_signal_log(conn, city="NYC", target_date=_past_date())
        # No settlement inserted

        from learning.loops import run_counterfactual_analysis
        entries = run_counterfactual_analysis(conn)

        assert entries == []
        count = conn.execute("SELECT COUNT(*) FROM regret_log").fetchone()[0]
        assert count == 0
