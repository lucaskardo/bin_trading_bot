"""
Phase 2 regression tests — run_id lineage, shadow strategy state, HRRR exception.

Written BEFORE fixes so they fail first; after fixes all must pass.
"""
from __future__ import annotations

import sqlite3

import pytest


# ─────────────────────────────────────────────────────────────────────────────
# BUG 4: run_id must reflect actual forecast data, not wall-clock time
# ─────────────────────────────────────────────────────────────────────────────

def _om_data(high_f: float, low_f: float = 55.0) -> dict:
    return {
        "daily": {
            "time": ["2026-04-01"],
            "temperature_2m_max": [high_f],
            "temperature_2m_min": [low_f],
        }
    }


class TestRunIdDataBased:
    """run_id must be derived from forecast content, not from datetime.now()."""

    def _parse(self, data, high_f=None):
        from clients.weather import _parse_open_meteo
        return _parse_open_meteo(data, "NYC", "2026-04-01", "GFS", "http://test")

    def test_same_data_produces_same_run_id(self):
        """Fetching identical data twice → identical run_id (same model cycle)."""
        from clients.weather import _parse_open_meteo
        data = _om_data(75.0)
        fc1 = _parse_open_meteo(data, "NYC", "2026-04-01", "GFS", "http://url1")
        fc2 = _parse_open_meteo(data, "NYC", "2026-04-01", "GFS", "http://url2")
        assert fc1.run_id == fc2.run_id

    def test_different_high_f_produces_different_run_id(self):
        """If the model updated the forecast value, run_id must change."""
        from clients.weather import _parse_open_meteo
        fc1 = _parse_open_meteo(_om_data(75.0), "NYC", "2026-04-01", "GFS", "url")
        fc2 = _parse_open_meteo(_om_data(78.0), "NYC", "2026-04-01", "GFS", "url")
        assert fc1.run_id != fc2.run_id

    def test_different_low_f_produces_different_run_id(self):
        """Low temp change also changes run_id."""
        from clients.weather import _parse_open_meteo
        fc1 = _parse_open_meteo(_om_data(75.0, 50.0), "NYC", "2026-04-01", "GFS", "url")
        fc2 = _parse_open_meteo(_om_data(75.0, 54.0), "NYC", "2026-04-01", "GFS", "url")
        assert fc1.run_id != fc2.run_id

    def test_different_model_produces_different_run_id(self):
        """Different model for same data → different run_id (includes model in hash)."""
        from clients.weather import _parse_open_meteo
        data = _om_data(75.0)
        fc1 = _parse_open_meteo(data, "NYC", "2026-04-01", "GFS",   "url")
        fc2 = _parse_open_meteo(data, "NYC", "2026-04-01", "ECMWF", "url")
        assert fc1.run_id != fc2.run_id

    def test_run_id_is_not_none(self):
        """run_id must always be set (non-None)."""
        from clients.weather import _parse_open_meteo
        fc = _parse_open_meteo(_om_data(75.0), "NYC", "2026-04-01", "GFS", "url")
        assert fc.run_id is not None
        assert len(fc.run_id) > 0


# ─────────────────────────────────────────────────────────────────────────────
# BUG 5: shadow strategy is_live must match docstring and selector
# ─────────────────────────────────────────────────────────────────────────────

class TestShadowStrategyState:
    """Both shadow strategies must have is_live=False consistently."""

    def test_model_release_is_not_live(self):
        from strategies.model_release import ModelReleaseStrategy
        assert ModelReleaseStrategy.is_live is False

    def test_disagreement_is_not_live(self):
        from strategies.disagreement import DisagreementStrategy
        assert DisagreementStrategy.is_live is False

    def test_value_entry_remains_live(self):
        from strategies.value_entry import ValueEntryStrategy
        assert ValueEntryStrategy.is_live is True

    def test_selector_treats_model_release_as_shadow(self):
        from strategy_router.selector import _strategy_is_live
        assert _strategy_is_live("model_release") is False

    def test_selector_treats_disagreement_as_shadow(self):
        from strategy_router.selector import _strategy_is_live
        assert _strategy_is_live("disagreement") is False

    def test_selector_treats_value_entry_as_live(self):
        from strategy_router.selector import _strategy_is_live
        assert _strategy_is_live("value_entry") is True


# ─────────────────────────────────────────────────────────────────────────────
# BUG 6: HRRR insert — duplicates silently ignored, real errors propagate
# ─────────────────────────────────────────────────────────────────────────────

def _make_test_db() -> sqlite3.Connection:
    """Create an in-memory DB with the full schema."""
    from state.db import init_db
    from pathlib import Path
    import tempfile
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    conn = init_db(Path(tmp.name))
    return conn


def _make_hrrr_forecast(run_id: str = "test_run_001"):
    from shared.types import ModelForecast
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    return ModelForecast(
        model_name="HRRR",
        city="NYC",
        target_date="2026-04-01",
        predicted_high_f=72.0,
        predicted_low_f=55.0,
        confidence=None,
        ensemble_members_f=None,
        run_id=run_id,
        publish_time=now,
        source_url="http://hrrr",
        fetched_at=now,
    )


class TestHRRRInsert:
    """_store_hrrr_forecast must use INSERT OR IGNORE and let real errors propagate."""

    def test_duplicate_hrrr_does_not_raise(self):
        """Inserting the same forecast twice must not raise."""
        from main import _store_hrrr_forecast
        conn = _make_test_db()
        fc = _make_hrrr_forecast()
        _store_hrrr_forecast(fc, conn)
        _store_hrrr_forecast(fc, conn)  # must not raise
        # Only one row should exist
        count = conn.execute(
            "SELECT COUNT(*) FROM forecasts WHERE city='NYC' AND model_name='HRRR' AND run_id='test_run_001'"
        ).fetchone()[0]
        assert count == 1

    def test_different_run_id_both_inserted(self):
        """Two forecasts with different run_ids must both be stored."""
        from main import _store_hrrr_forecast
        conn = _make_test_db()
        _store_hrrr_forecast(_make_hrrr_forecast("run_001"), conn)
        _store_hrrr_forecast(_make_hrrr_forecast("run_002"), conn)
        count = conn.execute(
            "SELECT COUNT(*) FROM forecasts WHERE city='NYC' AND model_name='HRRR'"
        ).fetchone()[0]
        assert count == 2

    def test_real_error_propagates(self):
        """
        A non-constraint error (closed connection) must NOT be silently swallowed.
        Current code has 'except Exception: pass' which hides real failures.
        After fix (INSERT OR IGNORE, no blanket except) it must raise.
        """
        from main import _store_hrrr_forecast
        conn = _make_test_db()
        conn.close()  # deliberately break the connection
        fc = _make_hrrr_forecast()
        with pytest.raises(Exception):
            _store_hrrr_forecast(fc, conn)
