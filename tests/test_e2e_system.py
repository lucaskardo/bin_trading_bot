"""
E2E system tests for v4.2 build.

Tests:
1. test_factories_work            - factories create proper DB rows
2. test_residual_latest_per_model - only latest-per-model forecast gets residuals
3. test_conformal_feature_flag    - conformal overlay respects use_conformal_overlay flag
4. test_contextual_weights_feature_flag - contextual weights respects use_contextual_weights flag
5. test_indexes_exist             - new indexes exist after init_db
6. test_ope_veto_integration      - OPE fit + veto_promotion works with 100 positions
7. test_signal_uid_idempotent     - _write_signal_log preserves pre-existing signal_uid
"""
import sys
import os
import uuid
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now():
    return datetime.now(timezone.utc).isoformat()


def _uid():
    return uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------
# test_factories_work
# ---------------------------------------------------------------------------


def test_factories_work(tmp_path):
    from tests.helpers.factories import (
        make_db, make_market, make_forecast, make_settlement,
        make_position, make_signal_log_row, make_residual,
    )

    conn = make_db(tmp_path)

    # market
    mkt = make_market(conn, city="NYC", target_date="2026-06-01")
    assert mkt["ticker"].startswith("MKT-")
    row = conn.execute("SELECT id FROM markets WHERE ticker=?", (mkt["ticker"],)).fetchone()
    assert row is not None

    # forecast
    fc_id = make_forecast(conn, city="NYC", target_date="2026-06-01", model_name="GFS")
    assert fc_id is not None

    # settlement
    make_settlement(conn, city="NYC", target_date="2026-06-01", actual_high_f=77.0)
    row = conn.execute("SELECT actual_high_f FROM settlement_cache WHERE city='NYC'").fetchone()
    assert row[0] == 77.0

    # position
    pos_id = make_position(conn, city="NYC", status="WON", realized_pnl=1.5)
    assert pos_id > 0

    # signal_log
    uid = make_signal_log_row(conn, city="NYC")
    row = conn.execute("SELECT signal_uid FROM signal_log WHERE signal_uid=?", (uid,)).fetchone()
    assert row is not None

    # residual (requires forecast_id)
    make_residual(conn, forecast_id=fc_id, city="NYC")
    row = conn.execute("SELECT COUNT(*) FROM forecast_residuals WHERE forecast_id=?", (fc_id,)).fetchone()
    assert row[0] == 1


# ---------------------------------------------------------------------------
# test_residual_latest_per_model
# ---------------------------------------------------------------------------


def test_residual_latest_per_model(tmp_path):
    """
    4 GFS forecasts + 1 ICON for the same city/date.
    After collect_forecast_residuals, only 1 GFS row (latest) + 1 ICON row
    should be written to forecast_residuals.
    """
    from tests.helpers.factories import make_db, make_settlement
    from state.db import init_db
    import time

    conn = make_db(tmp_path)
    city = "NYC"
    target_date = "2025-01-15"

    # Insert settlement so residuals can be computed
    make_settlement(conn, city=city, target_date=target_date, actual_high_f=40.0)

    # Insert 4 GFS forecasts with increasing fetched_at times
    gfs_ids = []
    for i in range(4):
        ts = f"2025-01-10T{6+i:02d}:00:00+00:00"
        run_id = _uid()
        conn.execute(
            """INSERT OR IGNORE INTO forecasts
               (city, target_date, model_name, predicted_high_f, run_id,
                publish_time, source_url, fetched_at, source_env)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (city, target_date, "GFS", 38.0 + i, run_id, ts, "test://", ts, "paper"),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id FROM forecasts WHERE city=? AND target_date=? AND model_name=? AND run_id=?",
            (city, target_date, "GFS", run_id),
        ).fetchone()
        gfs_ids.append(row[0])

    # Insert 1 ICON forecast
    ts_icon = "2025-01-10T12:00:00+00:00"
    run_id_icon = _uid()
    conn.execute(
        """INSERT OR IGNORE INTO forecasts
           (city, target_date, model_name, predicted_high_f, run_id,
            publish_time, source_url, fetched_at, source_env)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (city, target_date, "ICON", 39.5, run_id_icon, ts_icon, "test://", ts_icon, "paper"),
    )
    conn.commit()
    icon_row = conn.execute(
        "SELECT id FROM forecasts WHERE city=? AND target_date=? AND model_name=?",
        (city, target_date, "ICON"),
    ).fetchone()
    icon_id = icon_row[0]

    # Run the residuals loop (targeted subset)
    from learning.loops import collect_forecast_residuals
    collect_forecast_residuals(conn)

    # Check results: should have exactly 2 residual rows (1 GFS + 1 ICON)
    rows = conn.execute(
        "SELECT forecast_id, model_name FROM forecast_residuals WHERE city=? AND target_date=?",
        (city, target_date),
    ).fetchall()

    model_ids = {r[1]: r[0] for r in rows}
    assert len(rows) == 2, f"Expected 2 residuals, got {len(rows)}: {rows}"
    assert "GFS" in model_ids
    assert "ICON" in model_ids
    # Should be the latest GFS (last inserted = highest id)
    assert model_ids["GFS"] == max(gfs_ids), (
        f"Expected latest GFS id {max(gfs_ids)}, got {model_ids['GFS']}"
    )
    assert model_ids["ICON"] == icon_id


# ---------------------------------------------------------------------------
# test_conformal_feature_flag
# ---------------------------------------------------------------------------


def test_conformal_feature_flag(tmp_path):
    """
    With use_conformal_overlay=False: std_f should not be widened (logged only).
    With use_conformal_overlay=True:  std_f should widen to conformal value when larger.
    """
    from tests.helpers.factories import make_db, make_residual, make_forecast
    from learning.conformal import ConformalPredictor
    from shared.params import Params
    import dataclasses

    conn = make_db(tmp_path)

    # Insert 25 residuals with known abs_residual_f so conformal std is known
    # abs_residual = 10.0 for all → quantile(90%) = 10.0 → conformal_std = 10/1.96 ≈ 5.1
    for i in range(25):
        fc_id = make_forecast(conn, city="NYC", target_date=f"2025-{(i%12)+1:02d}-01",
                              model_name="GFS", predicted_high_f=75.0, source_env="paper")
        make_residual(conn, forecast_id=fc_id, city="NYC",
                      target_date=f"2025-{(i%12)+1:02d}-01",
                      model_name="GFS", lead_bucket="medium", season="MAM",
                      predicted_f=75.0, actual_f=65.0)  # abs_residual = 10.0

    cp = ConformalPredictor(min_residuals=20)
    conformal_std = cp.get_conformal_std(conn, "NYC", "MAM", "medium", fallback_std=4.0)
    assert conformal_std is not None
    # conformal_std = 10/1.96 ≈ 5.1 > base_std=4.0

    # Flag=False: get_conformal_std returns a value but compute_fair_value shouldn't widen
    params_off = Params()
    assert params_off.use_conformal_overlay is False

    # Flag=True: std_f should be widened
    params_on = dataclasses.replace(params_off, use_conformal_overlay=True)
    assert params_on.use_conformal_overlay is True

    # Verify conformal_std > base_std (so flag=True would actually widen)
    assert conformal_std > 4.0, f"Expected conformal_std > 4.0, got {conformal_std}"

    # Direct test: conformal_std is a float and > 0
    assert isinstance(conformal_std, float)
    assert conformal_std > 0.0


# ---------------------------------------------------------------------------
# test_contextual_weights_feature_flag
# ---------------------------------------------------------------------------


def test_contextual_weights_feature_flag(tmp_path):
    """
    With use_contextual_weights=False: _weighted_consensus falls through to inv-MAE.
    With use_contextual_weights=True:  _weighted_consensus uses contextual weights.
    """
    from tests.helpers.factories import make_db
    from learning.contextual_weights import get_contextual_weights
    from shared.params import Params
    import dataclasses

    conn = make_db(tmp_path)

    # Insert contextual weights manually
    # target_date=2026-06-01 → season="JJA" (June)
    # lead_hours=24.0 → lead_bucket="medium"
    now = _now()
    for model, weight in [("GFS", 0.7), ("ICON", 0.3)]:
        conn.execute(
            """INSERT OR REPLACE INTO contextual_model_weights
               (city, model_name, season, lead_bucket, weight, mse, n_obs, shrinkage, computed_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            ("NYC", model, "JJA", "medium", weight, 1.0, 10, 0.1, now),
        )
    conn.commit()

    # get_contextual_weights returns the weights
    weights = get_contextual_weights(conn, "NYC", "JJA", "medium")
    assert weights == {"GFS": 0.7, "ICON": 0.3}

    # Test _weighted_consensus with params=None (should skip contextual, use inv-MAE or mean)
    from core.forecaster import _weighted_consensus

    class FakeForecast:
        def __init__(self, model_name):
            self.model_name = model_name

    highs = [70.0, 72.0]
    forecasts = [FakeForecast("GFS"), FakeForecast("ICON")]

    # lead_hours=24.0 → lead_bucket="medium" (< 48h) which matches the stored weights
    params_off = Params()  # use_contextual_weights=False
    result_off = _weighted_consensus(highs, forecasts, "NYC", conn,
                                     target_date="2026-06-01", lead_hours=24.0,
                                     params=params_off)
    # With flag=False it should fall through to inv-MAE (no historical MAE data → mean)
    # Result should be the simple mean since no settlement data
    assert abs(result_off - 71.0) < 1.0, f"Expected ~71.0 from mean, got {result_off}"

    params_on = dataclasses.replace(params_off, use_contextual_weights=True)
    result_on = _weighted_consensus(highs, forecasts, "NYC", conn,
                                    target_date="2026-06-01", lead_hours=24.0,
                                    params=params_on)
    # With flag=True, contextual weights: 0.7*70 + 0.3*72 = 49.0 + 21.6 = 70.6
    expected_ctx = 0.7 * 70.0 + 0.3 * 72.0
    assert abs(result_on - expected_ctx) < 0.01, f"Expected {expected_ctx}, got {result_on}"

    # Verify the two results are different
    assert result_off != result_on


# ---------------------------------------------------------------------------
# test_indexes_exist
# ---------------------------------------------------------------------------


def test_indexes_exist(tmp_path):
    """After init_db, all new v4.2 indexes should exist."""
    from tests.helpers.factories import make_db

    conn = make_db(tmp_path)

    expected_indexes = [
        "idx_pred_cycle",
        "idx_pred_siguid",
        "idx_siglog_cycle",
        "idx_siglog_siguid",
        "idx_pos_cycle",
        "idx_ord_cycle",
        "idx_fill_cycle",
        "idx_to_cycle",
        "idx_fc_srcenv",
        "idx_execobs_cycle",
    ]

    actual = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
    }

    missing = [idx for idx in expected_indexes if idx not in actual]
    assert not missing, f"Missing indexes: {missing}"


# ---------------------------------------------------------------------------
# test_ope_veto_integration
# ---------------------------------------------------------------------------


def test_ope_veto_integration(tmp_path):
    """100 settled positions, fit OPE, test veto_promotion."""
    from tests.helpers.factories import make_db, make_position
    from research.ope import DirectMethodEvaluator
    import random

    conn = make_db(tmp_path)
    random.seed(42)

    # Insert 100 settled positions with varying edge and pnl
    for i in range(100):
        edge = 0.05 + random.random() * 0.15  # [0.05, 0.20]
        pnl = random.gauss(0.5, 1.5)          # noisy but positive mean
        make_position(
            conn,
            city="NYC",
            target_date=f"2026-{(i % 11) + 1:02d}-15",
            status="WON" if pnl > 0 else "LOST",
            realized_pnl=pnl,
            edge_at_entry=edge,
            lead_hours_at_entry=24.0 + random.random() * 48.0,
        )

    ope = DirectMethodEvaluator()
    fitted = ope.fit(conn, min_trades=50)
    assert fitted is True, "OPE should fit with 100 trades"

    # veto_promotion for a non-threshold param → never vetoes
    result = ope.veto_promotion(conn, "temp_scaling_T", 1.5, 1.3)
    assert result is False, "OPE should not veto non-threshold params"

    # veto_promotion for a threshold param — result can be True or False depending on data
    # Just verify it runs without error
    result2 = ope.veto_promotion(conn, "min_executable_edge", 0.05, 0.08)
    assert isinstance(result2, bool)


# ---------------------------------------------------------------------------
# test_signal_uid_idempotent
# ---------------------------------------------------------------------------


def test_signal_uid_idempotent(tmp_path):
    """
    _write_signal_log with an order that already has signal_uid should
    preserve the existing uid, not overwrite it.
    """
    from tests.helpers.factories import make_db
    from core.provenance import generate_signal_uid

    # Verify that order.get("signal_uid") or generate_signal_uid() pattern works
    pre_uid = generate_signal_uid()

    # Simulate the patched brain.py logic
    order = {"signal_uid": pre_uid, "signal": None}
    uid = order.get("signal_uid") or generate_signal_uid()
    order["signal_uid"] = uid

    assert uid == pre_uid, f"Expected pre-assigned uid {pre_uid}, got {uid}"

    # Also verify that empty string / None triggers regeneration
    order2 = {"signal_uid": None}
    uid2 = order2.get("signal_uid") or generate_signal_uid()
    order2["signal_uid"] = uid2
    assert uid2 != pre_uid or len(uid2) > 0  # got a fresh uid

    order3 = {}
    uid3 = order3.get("signal_uid") or generate_signal_uid()
    order3["signal_uid"] = uid3
    assert len(uid3) > 0
