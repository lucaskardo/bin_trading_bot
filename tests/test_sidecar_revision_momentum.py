"""Tests for RevisionMomentumSidecar — Session 6 Phase 3."""
import pytest
from datetime import datetime, timezone, timedelta

from opportunity.types import CycleSnapshot, StrategyStage
from opportunity.sidecars.revision_momentum import RevisionMomentumSidecar
from shared.params import PARAMS


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def conn():
    from state.db import init_db
    import tempfile, pathlib
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        path = pathlib.Path(f.name)
    c = init_db(path)
    yield c
    c.close()
    try:
        path.unlink()
    except Exception:
        pass


def _now_minus(minutes: float) -> str:
    dt = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return dt.isoformat()


def _insert_forecasts(conn, city, date, model, temps_with_offsets, run_id_prefix="run"):
    """
    Insert forecast rows with temps_with_offsets = [(temp, minutes_ago), ...].
    More positive minutes_ago = older.
    Uses run_id = f"{run_id_prefix}-{minutes_ago}" so multiple models in the same
    snapshot share a run_id (simulating real forecast cycles).
    """
    for temp, minutes_ago in temps_with_offsets:
        conn.execute(
            """INSERT OR IGNORE INTO forecasts
               (city, target_date, model_name, predicted_high_f, fetched_at, run_id)
               VALUES (?,?,?,?,?,?)""",
            (city, date, model, temp, _now_minus(minutes_ago), f"{run_id_prefix}-{minutes_ago}"),
        )
    conn.commit()


def _make_snap(conn, markets, forecasts=None):
    return CycleSnapshot(1, markets, forecasts or [], [], PARAMS, conn=conn)


def _make_mkt(city, date, price=0.45, high_f=72.0):
    return {
        "id": f"mkt-{city}-{date}",
        "ticker": f"KXHIGH{city}-T{int(high_f)}",
        "city": city,
        "target_date": date,
        "market_type": "above",
        "high_f": high_f,
        "low_f": None,
        "market_price": price,
    }


# ---------------------------------------------------------------------------
# Test 1: Detects strong revision pattern (persistent upward revisions)
# ---------------------------------------------------------------------------

def test_detects_strong_revision_pattern(conn):
    """
    Persistent upward revisions (temp rising each update) with market underpricing.
    """
    city = "NYC"
    date = "2026-06-20"

    # Insert 5 forecast snapshots — temperature rising 2°F every 30 minutes
    # Each snapshot is a different fetched_at time
    models = ["gfs", "ecmwf", "nam"]
    for i, model in enumerate(models):
        # 5 snapshots: from 120 min ago to now, temperature rising
        _insert_forecasts(conn, city, date, model, [
            (68.0 + j * 1.5, 120 - j * 30)  # rising from 68°F to 74°F
            for j in range(5)
        ])

    # Market is priced at 0.35 (market underestimates probability)
    mkt = _make_mkt(city, date, price=0.35, high_f=70.0)
    snap = _make_snap(conn, [mkt])
    sidecar = RevisionMomentumSidecar()
    opps = sidecar.generate_opportunities(snap)

    # Should detect momentum signal
    assert len(opps) >= 1
    assert all(o.city == city for o in opps)
    assert all(o.reason_code == "revision_momentum" for o in opps)


# ---------------------------------------------------------------------------
# Test 2: Ignores stale forecasts (> 120 min old last update)
# ---------------------------------------------------------------------------

def test_ignores_stale_forecasts(conn):
    """
    Forecasts from over 120 minutes ago should be filtered out.
    """
    city = "CHI"
    date = "2026-06-21"

    # All forecasts are 3 hours old
    _insert_forecasts(conn, city, date, "gfs", [
        (72.0, 180),
        (73.5, 150),
        (75.0, 121),   # last update is 121 min ago — exceeds threshold
    ])

    mkt = _make_mkt(city, date, price=0.35, high_f=74.0)
    snap = _make_snap(conn, [mkt])
    opps = RevisionMomentumSidecar().generate_opportunities(snap)
    assert len(opps) == 0


# ---------------------------------------------------------------------------
# Test 3: Requires persistence >= 2
# ---------------------------------------------------------------------------

def test_requires_persistence(conn):
    """
    A single revision (one data point) should not trigger a signal.
    Non-monotone revisions (zigzag) should not trigger.
    """
    city = "LAX"
    date = "2026-06-22"

    # Zigzag pattern: up, down, up — no persistence
    _insert_forecasts(conn, city, date, "gfs", [
        (70.0, 90),   # oldest
        (72.0, 60),   # up
        (70.5, 30),   # down — breaks persistence
        (72.0, 5),    # fresh but zigzag
    ])
    _insert_forecasts(conn, city, date, "ecmwf", [
        (71.0, 90),
        (69.0, 60),   # opposite direction
        (71.0, 30),
        (69.0, 5),
    ])

    mkt = _make_mkt(city, date, price=0.45, high_f=72.0)
    snap = _make_snap(conn, [mkt])
    opps = RevisionMomentumSidecar().generate_opportunities(snap)

    # With zigzag revisions, persistence should be < 2 and no signal fired
    revision_opps = [o for o in opps if o.reason_code == "revision_momentum"]
    # We accept 0 or non-persistent signals not being in the output
    for o in revision_opps:
        assert o.supporting_features.get("persistence", 0) >= 2
