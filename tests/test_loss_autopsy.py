"""
Phase 4 tests — Loss Autopsy.

Tests verify:
1. compute_loss_autopsy classifies losses by root cause correctly
2. No crash when no LOST positions exist
3. When "thin_edge" is >40% of losses for a city, recommended_min_edge is raised
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from state.db import init_db


def _make_db(tmp_path):
    return init_db(tmp_path / "test.db")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _insert_lost_position(
    conn,
    city: str = "NYC",
    *,
    model_spread_f: float = 2.0,
    lead_hours_at_entry: float = 24.0,
    edge_at_entry: float = 0.08,
    exit_reason: str = "",
    hold_time_hours: float = 10.0,
    realized_pnl: float = -5.0,
    distance_to_threshold_f: float = 3.0,
):
    conn.execute(
        """INSERT INTO positions
           (strategy_name, ticker, city, target_date, market_type, exchange,
            side, entry_price, size_usd, status, realized_pnl,
            edge_at_entry, lead_hours_at_entry, model_spread_f,
            distance_to_threshold_f, hold_time_hours, exit_reason,
            opened_at, closed_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("value_entry", f"KXTEST-{city}", city, "2099-06-01", "above", "kalshi",
         "YES", 0.45, 50.0, "LOST", realized_pnl,
         edge_at_entry, lead_hours_at_entry, model_spread_f,
         distance_to_threshold_f, hold_time_hours, exit_reason,
         _now(), _now(), _now()),
    )
    conn.commit()


def _ensure_city_performance(conn, city: str):
    """Upsert a minimal city_performance row so UPDATE can target it."""
    conn.execute(
        """INSERT OR IGNORE INTO city_performance
           (city, n_trades, win_rate, avg_pnl, avg_forecast_error, avg_edge,
            recommended_min_edge, computed_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (city, 0, None, None, None, None, None, _now()),
    )
    conn.commit()


class TestLossAutopsyClassifiesCorrectly:
    """compute_loss_autopsy classifies LOST positions by root cause."""

    def test_model_disagreement_classified(self, tmp_path):
        from learning.loops import compute_loss_autopsy

        conn = _make_db(tmp_path)
        # 5 positions with model_spread_f > 5.0 → "model_disagreement"
        for _ in range(5):
            _insert_lost_position(conn, "NYC", model_spread_f=6.5)
        # 3 with lead_hours_at_entry > 60 → "too_far_out"
        for _ in range(3):
            _insert_lost_position(conn, "NYC", lead_hours_at_entry=72.0)
        # 2 other
        for _ in range(2):
            _insert_lost_position(conn, "NYC", exit_reason="other")

        compute_loss_autopsy(conn)

        rows = conn.execute(
            "SELECT root_cause, n_losses, pct_of_city_losses FROM loss_autopsy WHERE city='NYC'"
        ).fetchall()

        by_cause = {r["root_cause"]: r for r in rows}
        assert "model_disagreement" in by_cause, (
            f"Expected 'model_disagreement' in {list(by_cause.keys())}"
        )
        disagreement_pct = float(by_cause["model_disagreement"]["pct_of_city_losses"])
        assert abs(disagreement_pct - 0.5) < 0.05, (
            f"Expected ~50% model_disagreement, got {disagreement_pct:.3f}"
        )

    def test_too_far_out_classified(self, tmp_path):
        from learning.loops import compute_loss_autopsy

        conn = _make_db(tmp_path)
        # 5 model disagreement, 3 too_far_out, 2 other
        for _ in range(5):
            _insert_lost_position(conn, "NYC", model_spread_f=6.5)
        for _ in range(3):
            _insert_lost_position(conn, "NYC", lead_hours_at_entry=72.0)
        for _ in range(2):
            _insert_lost_position(conn, "NYC")

        compute_loss_autopsy(conn)

        rows = conn.execute(
            "SELECT root_cause, pct_of_city_losses FROM loss_autopsy WHERE city='NYC'"
        ).fetchall()
        by_cause = {r["root_cause"]: float(r["pct_of_city_losses"]) for r in rows}
        assert "too_far_out" in by_cause, (
            f"Expected 'too_far_out' in {list(by_cause.keys())}"
        )
        assert abs(by_cause["too_far_out"] - 0.3) < 0.05, (
            f"Expected ~30% too_far_out, got {by_cause['too_far_out']:.3f}"
        )

    def test_loss_autopsy_table_created(self, tmp_path):
        from learning.loops import compute_loss_autopsy

        conn = _make_db(tmp_path)
        compute_loss_autopsy(conn)

        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        assert "loss_autopsy" in tables, "loss_autopsy table must exist after compute_loss_autopsy"


class TestLossAutopsyNoCrashOnNoData:
    """compute_loss_autopsy does not crash when no LOST positions exist."""

    def test_no_lost_positions(self, tmp_path):
        from learning.loops import compute_loss_autopsy

        conn = _make_db(tmp_path)
        try:
            compute_loss_autopsy(conn)
        except Exception as exc:
            pytest.fail(f"compute_loss_autopsy raised with no LOST positions: {exc}")

    def test_returns_nothing_raises_nothing(self, tmp_path):
        from learning.loops import compute_loss_autopsy

        conn = _make_db(tmp_path)
        result = compute_loss_autopsy(conn)
        # Function returns None (implicit)
        assert result is None


class TestDominantCauseUpdatesRecommendation:
    """When thin_edge is >40% of city losses with >= 5 losses, recommended_min_edge is raised."""

    def test_thin_edge_raises_recommended(self, tmp_path):
        from learning.loops import compute_loss_autopsy

        conn = _make_db(tmp_path)
        # Insert city_performance row first
        _ensure_city_performance(conn, "NYC")

        # 6 thin_edge losses (edge < 0.05), 4 other losses → 60% thin_edge > 40%
        for _ in range(6):
            _insert_lost_position(conn, "NYC", edge_at_entry=0.03,
                                  model_spread_f=1.0, lead_hours_at_entry=24.0)
        for _ in range(4):
            _insert_lost_position(conn, "NYC", edge_at_entry=0.08,
                                  exit_reason="other")

        compute_loss_autopsy(conn)

        row = conn.execute(
            "SELECT recommended_min_edge FROM city_performance WHERE city='NYC'"
        ).fetchone()
        assert row is not None, "city_performance row must exist for NYC"
        rec = row["recommended_min_edge"]
        assert rec is not None, "recommended_min_edge should be set after thin_edge dominates"
        assert rec > 0.03, (
            f"recommended_min_edge should be > avg losing edge (0.03), got {rec}"
        )

    def test_non_dominant_cause_does_not_update(self, tmp_path):
        from learning.loops import compute_loss_autopsy

        conn = _make_db(tmp_path)
        _ensure_city_performance(conn, "NYC")

        # Only 2 thin_edge losses out of 10 → 20% < 40% threshold
        for _ in range(2):
            _insert_lost_position(conn, "NYC", edge_at_entry=0.03)
        for _ in range(8):
            _insert_lost_position(conn, "NYC", model_spread_f=6.5)

        # Set initial recommended_min_edge to None
        conn.execute(
            "UPDATE city_performance SET recommended_min_edge=NULL WHERE city='NYC'"
        )
        conn.commit()

        compute_loss_autopsy(conn)

        row = conn.execute(
            "SELECT recommended_min_edge FROM city_performance WHERE city='NYC'"
        ).fetchone()
        # Should NOT be updated since thin_edge < 40%
        assert row is None or row["recommended_min_edge"] is None, (
            "Non-dominant thin_edge should not update recommended_min_edge"
        )
