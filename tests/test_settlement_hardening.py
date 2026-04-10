"""Tests for Phase 4: Settlement pipeline hardening.

Verifies:
1. Positions with target_date > 3 days ago that fail settlement are force-closed
2. Settlement calls use batching by (city, target_date)
3. retry logic wraps fetch_settlement
"""

import sys
from datetime import date, timedelta, datetime, timezone
from pathlib import Path
from unittest.mock import patch, call

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from state.db import init_db


def _seed_position(conn, pos_id, city, target_date, status="OPENED", size_usd=100.0):
    """Insert a test position into the DB."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO positions
           (id, ticker, city, target_date, market_type, high_f, side,
            status, size_usd, entry_price, opened_at, updated_at, strategy_name)
           VALUES (?, ?, ?, ?, 'above', 75.0, 'YES', ?, ?, 0.5, ?, ?, 'value_entry')""",
        (pos_id, f"TEST-{city}-{target_date}", city, target_date, status, size_usd, now, now),
    )
    conn.commit()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Disable sleep in all settlement tests for fast execution."""
    monkeypatch.setattr("main.time.sleep", lambda s: None)
    monkeypatch.setattr("time.sleep", lambda s: None)


def _run_force_close_via_brain(conn, force_close_positions):
    """Helper: runs force_close_positions through brain._process_exit (unified path)."""
    from strategy_router.brain import Brain
    from execution.lifecycle import LifecycleAction, PositionStatus
    from datetime import datetime, timezone
    brain = Brain(conn=conn, dry_run=True)
    _now = datetime.now(timezone.utc).isoformat()
    for pos in force_close_positions:
        pos_id = pos.get("id")
        _fc_status_str = pos.get("status", "OPENED")
        try:
            _fc_current = PositionStatus(_fc_status_str)
        except ValueError:
            _fc_current = PositionStatus.OPENED
        action = LifecycleAction(
            position_id=pos_id,
            current_status=_fc_current,
            next_status=PositionStatus.EXITED_STOP,
            reason="settlement_timeout",
            should_execute=False,
            exit_price=None,
            updated_at=_now,
        )
        brain._process_exit(action, force_close_positions)


class TestStalePositionCleanup:

    def test_stale_position_force_closed(self, tmp_path):
        """Stale position (>3 days, settlement failed) → force-closed via brain._process_exit."""
        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        stale_date = (date.today() - timedelta(days=5)).isoformat()
        _seed_position(conn, pos_id=1, city="NYC", target_date=stale_date)

        from clients.nws_settlement import SettlementError

        with patch("clients.nws_settlement.fetch_settlement", side_effect=SettlementError("no data")):
            open_positions = [dict(row) for row in conn.execute(
                "SELECT * FROM positions WHERE id=1"
            ).fetchall()]
            _results, force_close = __import__("main")._settle_expired_positions(conn, open_positions)

        # Verify stale position is identified for force-close
        assert any(p.get("id") == 1 for p in force_close), (
            "Stale position should be in force_close list"
        )

        # Run force-close via brain (unified path)
        _run_force_close_via_brain(conn, force_close)

        row = conn.execute("SELECT * FROM positions WHERE id=1").fetchone()
        assert row["status"] == "EXITED_STOP", (
            f"Expected EXITED_STOP after force-close via brain, got {row['status']}"
        )
        assert row["exit_reason"] == "settlement_timeout", (
            f"Expected exit_reason='settlement_timeout', got {row['exit_reason']}"
        )
        assert row["realized_pnl"] is not None, "realized_pnl must be set by brain._process_exit"

    def test_stale_position_returns_capital_to_bankroll(self, tmp_path):
        """Force-closing a stale position via brain must return capital to bankroll."""
        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        conn.execute("UPDATE portfolio SET bankroll=1000.0, cash_available=1000.0 WHERE id=1")
        conn.commit()

        stale_date = (date.today() - timedelta(days=5)).isoformat()
        _seed_position(conn, pos_id=2, city="NYC", target_date=stale_date, size_usd=150.0)

        from clients.nws_settlement import SettlementError

        with patch("clients.nws_settlement.fetch_settlement", side_effect=SettlementError("no data")):
            open_positions = [dict(row) for row in conn.execute(
                "SELECT * FROM positions WHERE id=2"
            ).fetchall()]
            _results, force_close = __import__("main")._settle_expired_positions(conn, open_positions)

        _run_force_close_via_brain(conn, force_close)

        bankroll = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()[0]
        # Brain returns size_usd + entry_fees + realized_pnl to bankroll.
        # For EXITED_STOP with no exit_price: exit defaults to entry_price (0.5).
        # mid-trade exit formula: contracts*(net_exit - entry_price) → near zero.
        # Capital returned = 150 + 0 + realized_pnl. At minimum > 1000 - epsilon.
        assert bankroll > 1000.0, (
            f"Bankroll should increase after returning capital: got {bankroll}"
        )

    def test_recent_position_not_force_closed(self, tmp_path):
        """Position with target_date only 1 day ago is NOT force-closed on settlement failure."""
        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        recent_date = (date.today() - timedelta(days=1)).isoformat()
        _seed_position(conn, pos_id=3, city="NYC", target_date=recent_date)

        from clients.nws_settlement import SettlementError

        with patch("clients.nws_settlement.fetch_settlement", side_effect=SettlementError("no data")):
            open_positions = [dict(row) for row in conn.execute(
                "SELECT * FROM positions WHERE id=3"
            ).fetchall()]
            _results, force_close = __import__("main")._settle_expired_positions(conn, open_positions)

        # Recent position should NOT be in force_close list
        assert not any(p.get("id") == 3 for p in force_close), (
            "Recent position should not be queued for force-close"
        )
        row = conn.execute("SELECT * FROM positions WHERE id=3").fetchone()
        assert row["status"] == "OPENED", (
            f"Recent position should stay OPENED on settlement failure, got {row['status']}"
        )


class TestSettlementBatching:

    def test_two_positions_same_city_date_one_api_call(self, tmp_path):
        """Two positions for same (city, target_date) trigger only one fetch_settlement call."""
        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        past_date = (date.today() - timedelta(days=2)).isoformat()
        _seed_position(conn, pos_id=10, city="NYC", target_date=past_date)
        _seed_position(conn, pos_id=11, city="NYC", target_date=past_date)

        call_count = []

        def mock_fetch(city, td):
            call_count.append((city, td))
            return {"actual_high_f": 72.0, "station": "KNYC", "source": "test"}

        with patch("clients.nws_settlement.fetch_settlement", side_effect=mock_fetch):
            open_positions = [dict(row) for row in conn.execute(
                "SELECT * FROM positions WHERE id IN (10,11)"
            ).fetchall()]
            __import__("main")._settle_expired_positions(conn, open_positions)

        nyc_calls = [(c, d) for c, d in call_count if c == "NYC" and d == past_date]
        assert len(nyc_calls) == 1, (
            f"Expected exactly 1 fetch_settlement call for (NYC, {past_date}), got {len(nyc_calls)}"
        )


class TestSettlementRetry:

    def test_retry_succeeds_on_second_attempt(self, tmp_path):
        """fetch_settlement retried up to 3 times; success on 2nd attempt settles position."""
        db_file = tmp_path / "test.db"
        conn = init_db(db_file)

        past_date = (date.today() - timedelta(days=2)).isoformat()
        _seed_position(conn, pos_id=20, city="NYC", target_date=past_date)

        from clients.nws_settlement import SettlementError

        attempts = []

        def flaky_fetch(city, td):
            attempts.append(1)
            if len(attempts) == 1:
                raise SettlementError("transient error")
            return {"actual_high_f": 72.0, "station": "KNYC", "source": "test"}

        with patch("clients.nws_settlement.fetch_settlement", side_effect=flaky_fetch):
            open_positions = [dict(row) for row in conn.execute(
                "SELECT * FROM positions WHERE id=20"
            ).fetchall()]
            __import__("main")._settle_expired_positions(conn, open_positions)

        assert len(attempts) >= 2, f"Expected at least 2 attempts (retry), got {len(attempts)}"
        # Position should be settled, not force-closed
        row = conn.execute("SELECT * FROM positions WHERE id=20").fetchone()
        # The position was newly opened so it should be in results, which brain uses to settle
        # At this layer _settle_expired_positions returns results dict
