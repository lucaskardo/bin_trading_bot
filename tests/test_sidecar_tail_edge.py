"""Tests for TailEdgeSidecar — Session 6 Phase 1."""
import pytest
import math
from datetime import datetime, timezone
from unittest.mock import patch

from opportunity.types import CycleSnapshot, StrategyStage
from opportunity.sidecars.tail_edge import TailEdgeSidecar, _MIN_EDGE, _MIN_OBS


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


def _now():
    return datetime.now(timezone.utc).isoformat()


def _make_forecast(city, date, temp, model="gfs"):
    from shared.types import ModelForecast
    return ModelForecast(city=city, target_date=date, model_name=model, predicted_high_f=temp)


def _insert_positions(conn, city, entry_price, n_won, n_lost):
    """Insert won/lost positions for a given city and entry_price bucket."""
    for i in range(n_won):
        conn.execute(
            """INSERT INTO positions
               (strategy_name, ticker, city, target_date, side, size_usd,
                entry_price, status, opened_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ("test", f"T{i}W", city, "2026-01-01", "YES", 10.0,
             entry_price, "WON", _now(), _now()),
        )
    for i in range(n_lost):
        conn.execute(
            """INSERT INTO positions
               (strategy_name, ticker, city, target_date, side, size_usd,
                entry_price, status, opened_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ("test", f"T{i}L", city, "2026-01-01", "YES", 10.0,
             entry_price, "LOST", _now(), _now()),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Test 1: Finds opportunity for extreme-priced market with enough data
# ---------------------------------------------------------------------------

def test_finds_extreme_opportunity(conn):
    city = "NYC"
    date = "2026-06-15"
    # Market priced at 0.15 (very low) — if forecasts suggest ~0.25+ → edge
    # Insert 25 won, 5 lost for this price bucket (decile 1: 0.10-0.20)
    # That gives win_rate = 0.833 >> market_price → clear YES edge
    _insert_positions(conn, city, 0.15, n_won=25, n_lost=5)

    from shared.params import PARAMS
    mkt = {
        "id": "mkt-01",
        "ticker": "KXHIGHNYC-T72",
        "city": city,
        "target_date": date,
        "market_type": "above",
        "high_f": 72.0,
        "market_price": 0.15,
    }
    forecasts = [_make_forecast(city, date, 75.0 + i * 0.5) for i in range(4)]
    snap = CycleSnapshot(1, [mkt], forecasts, [], PARAMS, conn=conn)

    sidecar = TailEdgeSidecar()
    opps = sidecar.generate_opportunities(snap)
    assert len(opps) >= 1
    assert opps[0].predicted_edge >= _MIN_EDGE
    assert opps[0].city == city


# ---------------------------------------------------------------------------
# Test 2: Skips markets with thin data (< _MIN_OBS)
# ---------------------------------------------------------------------------

def test_skips_thin_data(conn):
    city = "NYC"
    date = "2026-06-16"
    # Only 10 observations — below _MIN_OBS=20
    _insert_positions(conn, city, 0.15, n_won=8, n_lost=2)

    from shared.params import PARAMS
    mkt = {
        "id": "mkt-02",
        "ticker": "KXHIGHNYC-T72",
        "city": city,
        "target_date": date,
        "market_type": "above",
        "high_f": 72.0,
        "market_price": 0.15,
    }
    forecasts = [_make_forecast(city, date, 75.0)]
    snap = CycleSnapshot(1, [mkt], forecasts, [], PARAMS, conn=conn)

    sidecar = TailEdgeSidecar()
    opps = sidecar.generate_opportunities(snap)
    assert len(opps) == 0


# ---------------------------------------------------------------------------
# Test 3: Calibration is monotonically non-decreasing
# ---------------------------------------------------------------------------

def test_calibration_is_monotonic(conn):
    """Isotonic-calibrated probabilities must be non-decreasing with price."""
    city = "CHI"
    # Insert positions spanning price range 0.1-0.9 with realistic win rates
    # Low prices: low win rates; high prices: high win rates
    for price, n_won, n_lost in [
        (0.15, 5, 15),   # 25% win rate
        (0.35, 12, 8),   # 60% win rate
        (0.55, 16, 4),   # 80% win rate
        (0.75, 19, 1),   # 95% win rate
    ]:
        _insert_positions(conn, city, price, n_won=n_won, n_lost=n_lost)

    sidecar = TailEdgeSidecar()
    prices = [0.15, 0.35, 0.55, 0.75]
    calibrated = [sidecar._calibrate(conn, city, p) for p in prices]

    # All should return a value (enough data)
    assert all(c is not None for c in calibrated)

    # Monotonically non-decreasing (isotonic guarantee)
    for i in range(len(calibrated) - 1):
        assert calibrated[i] <= calibrated[i + 1] + 1e-9, (
            f"Not monotonic at index {i}: {calibrated[i]} > {calibrated[i+1]}"
        )
