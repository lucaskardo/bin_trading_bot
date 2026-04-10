"""
Phase 0 — Lifecycle fix tests.

Verifies that brain.run_cycle() persists OPENED → HOLDING transitions,
not just terminal exits.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from unittest.mock import patch

import pytest

from shared.params import Params
from shared.types import ModelForecast
from state.db import init_db
from strategy_router.brain import Brain
from execution.lifecycle import process_position, PositionStatus


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _db(tmp_path):
    return init_db(tmp_path / "lifecycle_fix.db")


def _params(**kw) -> Params:
    p = Params()
    p.base_std_f = 4.0
    p.temp_scaling_T = 1.0
    p.use_empirical_ensemble = False
    p.use_monte_carlo = False
    p.min_executable_edge = 0.05
    p.min_depth_usd = 0.0
    p.min_open_interest = 0
    p.bracket_distance_min_f = 0.0
    p.skip_same_day_markets = False
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def _load_open_positions(conn) -> list[dict]:
    """Mirrors main._load_open_positions."""
    rows = conn.execute(
        """SELECT * FROM positions
           WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE',
                                'EXITED_STOP','EXITED_PRE_SETTLEMENT')"""
    ).fetchall()
    return [dict(r) for r in rows]


def _future_date(days=5):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _insert_opened_position(conn, ticker="KXHIGH-NYC-75", city="NYC",
                             target_date=None, side="YES",
                             entry_price=0.40, size_usd=50.0) -> int:
    if target_date is None:
        target_date = _future_date()
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "INSERT INTO positions (ticker, city, target_date, market_type, side, "
        "entry_price, size_usd, status, strategy_name, opened_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (ticker, city, target_date, "above", side,
         entry_price, size_usd, "OPENED", "value_entry", now),
    )
    conn.commit()
    return cur.lastrowid


def _forecast(city="NYC", target_date=None, predicted_high_f=80.0) -> ModelForecast:
    if target_date is None:
        target_date = _future_date()
    return ModelForecast(
        model_name="GFS",
        city=city,
        target_date=target_date,
        predicted_high_f=predicted_high_f,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestOpenedToHoldingTransition:
    def test_opened_position_becomes_holding_after_one_cycle(self, tmp_path):
        """A position inserted as OPENED must be HOLDING after one brain.run_cycle()."""
        conn = _db(tmp_path)
        pos_id = _insert_opened_position(conn)
        brain = Brain(conn=conn, params=_params(), dry_run=True)
        forecasts = [_forecast()]
        open_positions = _load_open_positions(conn)

        brain.run_cycle([], forecasts, open_positions=open_positions)

        row = conn.execute(
            "SELECT status FROM positions WHERE id=?", (pos_id,)
        ).fetchone()
        assert row is not None
        assert row[0] == "HOLDING", (
            f"Expected HOLDING but got {row[0]}. "
            "brain.run_cycle() is discarding OPENED→HOLDING transitions."
        )

    def test_multiple_opened_positions_all_become_holding(self, tmp_path):
        """All OPENED positions must transition to HOLDING in one cycle."""
        conn = _db(tmp_path)
        ids = [
            _insert_opened_position(conn, ticker=f"KXHIGH-NYC-{70+i}", city="NYC",
                                    target_date=_future_date(days=3+i))
            for i in range(3)
        ]
        brain = Brain(conn=conn, params=_params(), dry_run=True)
        forecasts = [_forecast(target_date=_future_date(days=3+i)) for i in range(3)]
        open_positions = _load_open_positions(conn)

        brain.run_cycle([], forecasts, open_positions=open_positions)

        for pos_id in ids:
            row = conn.execute(
                "SELECT status FROM positions WHERE id=?", (pos_id,)
            ).fetchone()
            assert row[0] == "HOLDING", (
                f"Position {pos_id} expected HOLDING but got {row[0]}"
            )

    def test_holding_position_stays_holding_without_exit_conditions(self, tmp_path):
        """A HOLDING position with no exit conditions stays HOLDING (not regressed)."""
        conn = _db(tmp_path)
        now = datetime.now(timezone.utc).isoformat()
        target_date = _future_date(days=5)
        cur = conn.execute(
            "INSERT INTO positions (ticker, city, target_date, market_type, side, "
            "entry_price, size_usd, status, strategy_name, opened_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("KXHIGH-NYC-75", "NYC", target_date, "above", "YES",
             0.40, 50.0, "HOLDING", "value_entry", now),
        )
        conn.commit()
        pos_id = cur.lastrowid

        brain = Brain(conn=conn, params=_params(), dry_run=True)
        forecasts = [_forecast(target_date=target_date, predicted_high_f=80.0)]
        open_positions = _load_open_positions(conn)

        brain.run_cycle([], forecasts, open_positions=open_positions)

        row = conn.execute(
            "SELECT status FROM positions WHERE id=?", (pos_id,)
        ).fetchone()
        # Should still be HOLDING or a valid exit — NOT back to OPENED
        assert row[0] != "OPENED", (
            f"Position regressed from HOLDING back to OPENED — that's wrong"
        )


def _make_holding_pos(city="NYC", target_date=None, entry_price=0.40, side="YES"):
    td = target_date or (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
    now = datetime.now(timezone.utc).isoformat()
    return {
        "id": 1, "city": city, "target_date": td, "side": side,
        "entry_price": entry_price, "current_price": 0.40, "size_usd": 50.0,
        "high_f": 75.0, "low_f": None, "market_type": "above",
        "status": "HOLDING", "opened_at": now, "exchange": "polymarket",
    }


class TestLeadTimeAwareReversal:
    """Phase 5A: reversal threshold widens at longer leads.

    Exit Rule 2 (forecast_reversal) fires BEFORE Exit Rule 3 (convergence).
    At <=48h: threshold=-0.05, so edge=-0.07 triggers forecast_reversal.
    At >72h:  threshold=-0.10, so edge=-0.07 does NOT trigger forecast_reversal
              (Exit Rule 3/convergence fires instead since edge is still negative).
    At >72h:  edge=-0.11 DOES trigger forecast_reversal (crosses -0.10).
    """

    @pytest.mark.parametrize("lead_h,fair_value,expect_reversal", [
        # net_exit_value for YES at 0.40 polymarket ≈ 0.378
        # edge = fair_value - 0.378
        # At <=48h: threshold -0.05; fair=0.32 → edge=-0.058 → forecast_reversal
        (24.0, 0.32, True),
        # At >48h: threshold -0.08; fair=0.32 → edge=-0.058 > -0.08 → no forecast_reversal
        (55.0, 0.32, False),
        # At >72h: threshold -0.10; fair=0.32 → edge=-0.058 > -0.10 → no forecast_reversal
        (80.0, 0.32, False),
        # At >72h: fair=0.27 → edge=-0.108 < -0.10 → forecast_reversal
        (80.0, 0.27, True),
        # At >48h: fair=0.28 → edge=-0.098 < -0.08 → forecast_reversal
        (55.0, 0.28, True),
    ])
    def test_reversal_threshold_by_lead_time(self, lead_h, fair_value, expect_reversal):
        """Verify the correct exit reason based on lead time and fair value.

        net_exit_value for YES at current_price=0.40 on polymarket = 0.378.
        We use fair_value to control updated_edge = fair_value - net_exit_value.
        """
        pos = _make_holding_pos()
        params = _params(stale_forecast_hours=999.0, pre_settlement_exit_enabled=True)
        with (
            patch("execution.lifecycle._is_forecast_stale", return_value=False),
            patch("execution.lifecycle._compute_fair_value", return_value=fair_value),
            patch("execution.lifecycle._hours_to_settlement", return_value=lead_h),
        ):
            action = process_position(pos, [], params=params)

        if expect_reversal:
            assert action.reason == "forecast_reversal", (
                f"lead={lead_h}h fair={fair_value}: expected forecast_reversal, got {action.reason}"
            )
            assert action.next_status == PositionStatus.EXITED_STOP
        else:
            assert action.reason != "forecast_reversal", (
                f"lead={lead_h}h fair={fair_value}: unexpected forecast_reversal exit"
            )


class TestPreSettlementExitDisabled:
    """Phase 5B: pre_settlement_exit_enabled=False prevents EXITED_PRE_SETTLEMENT."""

    def test_pre_settlement_exit_fires_when_enabled(self):
        """With pre_settlement_exit_enabled=True, near-settlement thin-edge positions exit."""
        pos = _make_holding_pos(entry_price=0.40)
        # unrealized = net_exit_value - entry_price ≈ 0.40 - 0.40 = 0.00 < 0.03 → fires
        params = _params(stale_forecast_hours=999.0, pre_settlement_exit_enabled=True)
        with (
            patch("execution.lifecycle._is_forecast_stale", return_value=False),
            patch("execution.lifecycle._compute_fair_value", return_value=0.40),
            patch("execution.lifecycle._hours_to_settlement", return_value=2.0),
        ):
            action = process_position(pos, [], params=params)

        assert action.next_status == PositionStatus.EXITED_PRE_SETTLEMENT, (
            f"Expected EXITED_PRE_SETTLEMENT with enabled=True, got {action.next_status}"
        )

    def test_pre_settlement_exit_disabled_in_paper_mode(self):
        """With pre_settlement_exit_enabled=False, positions survive to settlement (WON/LOST)."""
        pos = _make_holding_pos(entry_price=0.40)
        params = _params(stale_forecast_hours=999.0, pre_settlement_exit_enabled=False)
        with (
            patch("execution.lifecycle._is_forecast_stale", return_value=False),
            patch("execution.lifecycle._compute_fair_value", return_value=0.40),
            patch("execution.lifecycle._hours_to_settlement", return_value=2.0),
        ):
            action = process_position(pos, [], params=params)

        assert action.next_status != PositionStatus.EXITED_PRE_SETTLEMENT, (
            f"Pre-settlement exit fired despite pre_settlement_exit_enabled=False"
        )

    def test_settlement_result_produces_won_lost_regardless_of_param(self):
        """Settlement result always produces WON/LOST regardless of pre_settlement_exit_enabled."""
        for enabled in (True, False):
            pos = _make_holding_pos(entry_price=0.40)
            params = _params(pre_settlement_exit_enabled=enabled)
            action = process_position(
                pos, [], settlement_result={"won": True, "actual_high_f": 80.0}, params=params
            )
            assert action.next_status == PositionStatus.WON, (
                f"Settlement with enabled={enabled} should always give WON, got {action.next_status}"
            )


class TestSettlementDayHolding:
    """Fix: target_date == today must produce no_coverage_hold, not stale_forecast.

    Root cause: lifecycle.py line 202 used <= instead of <.
    With <=, settlement day was treated as "past" → stale exit fired before
    _settle_expired_positions could run (which only processes target_date < today).
    """

    def _make_today_pos(self, side="YES"):
        from datetime import date
        td = date.today().isoformat()
        now = datetime.now(timezone.utc).isoformat()
        return {
            "id": 1, "city": "NYC", "target_date": td, "side": side,
            "entry_price": 0.40, "current_price": 0.40, "size_usd": 50.0,
            "high_f": 75.0, "low_f": None, "market_type": "above",
            "status": "HOLDING", "opened_at": now, "exchange": "polymarket",
        }

    def _make_yesterday_pos(self, side="YES"):
        from datetime import date, timedelta
        td = (date.today() - timedelta(days=1)).isoformat()
        now = datetime.now(timezone.utc).isoformat()
        return {
            "id": 2, "city": "NYC", "target_date": td, "side": side,
            "entry_price": 0.40, "current_price": 0.40, "size_usd": 50.0,
            "high_f": 75.0, "low_f": None, "market_type": "above",
            "status": "HOLDING", "opened_at": now, "exchange": "polymarket",
        }

    def test_settlement_day_produces_no_coverage_hold(self):
        """On target_date == today with missing forecasts: hold, don't exit."""
        pos = self._make_today_pos()
        params = _params(stale_forecast_hours=48.0)
        with (
            patch("execution.lifecycle._is_forecast_stale", return_value=True),
            patch("execution.lifecycle._forecast_coverage_status", return_value="missing"),
            patch("execution.lifecycle._compute_fair_value", return_value=None),
        ):
            action = process_position(pos, [], params=params)
        assert action.reason == "no_coverage_hold", (
            f"Settlement day should produce no_coverage_hold, got {action.reason}. "
            "Fix: lifecycle.py _td_past check must use < not <=."
        )
        assert action.next_status == PositionStatus.HOLDING

    def test_yesterday_with_missing_forecasts_still_exits(self):
        """Past target_date + missing forecasts still produces stale_forecast exit."""
        pos = self._make_yesterday_pos()
        params = _params(stale_forecast_hours=48.0)
        with (
            patch("execution.lifecycle._is_forecast_stale", return_value=True),
            patch("execution.lifecycle._forecast_coverage_status", return_value="missing"),
            patch("execution.lifecycle._compute_fair_value", return_value=None),
        ):
            action = process_position(pos, [], params=params)
        assert action.reason == "stale_forecast", (
            f"Past target_date + missing forecasts should still exit, got {action.reason}"
        )
        assert action.next_status == PositionStatus.EXITED_STOP


class TestNullCurrentPrice:
    def test_process_position_returns_hold_when_current_price_none(self):
        """lifecycle must not fall back to entry_price when current_price is None."""
        pos = _make_holding_pos()
        pos["current_price"] = None   # the scenario under test
        params = _params()
        action = process_position(pos, [], params=params)
        assert action.next_status == PositionStatus.HOLDING
        assert action.reason == "no_current_price"
        assert action.exit_price is None
        assert action.should_execute is False
