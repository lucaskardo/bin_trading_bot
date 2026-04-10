"""
Phase 3c — Settlement pipeline tests.

Tests cover: _parse_iem_response, _load_cache / _save_cache, fetch_settlement
with mocked HTTP (IEM fallback, Open-Meteo fallback, cache hit), SettlementError,
STATION_MAP coverage, result dict structure.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from clients.nws_settlement import (
    _parse_iem_response,
    _load_cache,
    _save_cache,
    fetch_settlement,
    SettlementError,
    STATION_MAP,
    _DB_PATH_OVERRIDE,
)
import clients.nws_settlement as _nws_mod
from state.db import init_db


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _set_db_override(tmp_path: Path):
    """Point the settlement module's _DB_PATH_OVERRIDE to a tmp db."""
    db_path = tmp_path / "settlement.db"
    conn = init_db(db_path)
    _nws_mod._DB_PATH_OVERRIDE = db_path
    return conn, db_path


def _clear_db_override():
    _nws_mod._DB_PATH_OVERRIDE = None


def _iem_csv(station="KLGA", temps=None) -> str:
    """Build a minimal IEM CSV response."""
    if temps is None:
        temps = [68.0, 72.0, 75.0, 71.0]
    header = "station,valid,tmpf"
    lines = [header]
    for i, t in enumerate(temps):
        lines.append(f"{station},2026-06-15 {i:02d}:00,{t}")
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# STATION_MAP coverage
# ─────────────────────────────────────────────────────────────────────────────

class TestStationMap:
    def test_core_us_cities_present(self):
        for city in ["NYC", "CHI", "MIA", "LA", "DC", "SF", "BOS", "DAL", "ATL"]:
            assert city in STATION_MAP, f"Missing {city} in STATION_MAP"

    def test_all_values_are_icao_codes(self):
        """ICAO codes are 4 uppercase letters."""
        for city, station in STATION_MAP.items():
            assert len(station) == 4, f"{city}: station '{station}' is not 4 chars"
            assert station.isupper() or station[0] in "KRE", f"{city}: station '{station}' doesn't look like ICAO"

    def test_unknown_city_raises_key_error(self):
        with pytest.raises(KeyError):
            fetch_settlement("UNKNOWN_CITY_XYZ", "2026-06-15")


# ─────────────────────────────────────────────────────────────────────────────
# _parse_iem_response()
# ─────────────────────────────────────────────────────────────────────────────

class TestParseIEMResponse:
    def test_returns_max_temperature(self):
        csv = _iem_csv(temps=[68.0, 72.0, 75.0, 71.0])
        result = _parse_iem_response(csv, "KLGA", "2026-06-15")
        assert result == pytest.approx(75.0)

    def test_single_observation(self):
        csv = _iem_csv(temps=[70.0])
        result = _parse_iem_response(csv, "KLGA", "2026-06-15")
        assert result == pytest.approx(70.0)

    def test_skips_missing_values(self):
        """M (missing) values should be skipped."""
        header = "station,valid,tmpf"
        lines = [header, "KLGA,2026-06-15 00:00,M", "KLGA,2026-06-15 01:00,73.0"]
        result = _parse_iem_response("\n".join(lines), "KLGA", "2026-06-15")
        assert result == pytest.approx(73.0)

    def test_skips_trace_values(self):
        """T (trace) values should be skipped."""
        header = "station,valid,tmpf"
        lines = [header, "KLGA,2026-06-15 00:00,T", "KLGA,2026-06-15 01:00,70.0"]
        result = _parse_iem_response("\n".join(lines), "KLGA", "2026-06-15")
        assert result == pytest.approx(70.0)

    def test_all_missing_raises_settlement_error(self):
        header = "station,valid,tmpf"
        lines = [header, "KLGA,2026-06-15 00:00,M", "KLGA,2026-06-15 01:00,M"]
        with pytest.raises(SettlementError):
            _parse_iem_response("\n".join(lines), "KLGA", "2026-06-15")

    def test_empty_response_raises_settlement_error(self):
        with pytest.raises(SettlementError):
            _parse_iem_response("", "KLGA", "2026-06-15")

    def test_header_only_raises_settlement_error(self):
        with pytest.raises(SettlementError):
            _parse_iem_response("station,valid,tmpf", "KLGA", "2026-06-15")

    def test_negative_temperatures(self):
        """Negative temperatures (winter) should be parsed correctly."""
        csv = _iem_csv(temps=[-5.0, -3.0, 2.0, -1.0])
        result = _parse_iem_response(csv, "KLGA", "2026-06-15")
        assert result == pytest.approx(2.0)

    def test_decimal_temperatures(self):
        csv = _iem_csv(temps=[72.5, 74.3, 76.1])
        result = _parse_iem_response(csv, "KLGA", "2026-06-15")
        assert result == pytest.approx(76.1)


# ─────────────────────────────────────────────────────────────────────────────
# _load_cache() / _save_cache() — SQLite cache
# ─────────────────────────────────────────────────────────────────────────────

class TestSettlementCache:
    def test_save_and_load_cache(self, tmp_path):
        conn, _ = _set_db_override(tmp_path)
        try:
            result = {
                "actual_high_f": 78.0,
                "station": "KLGA",
                "source_url": "http://test.com",
                "source": "iem_asos",
            }
            _save_cache("NYC", "2026-06-15", result)
            loaded = _load_cache("NYC", "2026-06-15")
            assert loaded is not None
            assert loaded["actual_high_f"] == pytest.approx(78.0)
            assert loaded["station"] == "KLGA"
            assert loaded["source"] == "cache"  # load always returns "cache"
        finally:
            _clear_db_override()

    def test_cache_miss_returns_none(self, tmp_path):
        conn, _ = _set_db_override(tmp_path)
        try:
            result = _load_cache("NYC", "2099-01-01")
            assert result is None
        finally:
            _clear_db_override()

    def test_cache_overwrite_with_replace(self, tmp_path):
        conn, _ = _set_db_override(tmp_path)
        try:
            _save_cache("NYC", "2026-06-15", {"actual_high_f": 75.0, "station": "KLGA", "source_url": ""})
            _save_cache("NYC", "2026-06-15", {"actual_high_f": 80.0, "station": "KLGA", "source_url": ""})
            loaded = _load_cache("NYC", "2026-06-15")
            assert loaded is not None
            assert loaded["actual_high_f"] == pytest.approx(80.0)
        finally:
            _clear_db_override()

    def test_no_db_returns_none_gracefully(self):
        """When DB is unavailable (_DB_PATH_OVERRIDE=None, no bot.db), cache returns None."""
        _clear_db_override()
        result = _load_cache("NYC", "2099-12-31")
        assert result is None


# ─────────────────────────────────────────────────────────────────────────────
# fetch_settlement() — with mocked HTTP
# ─────────────────────────────────────────────────────────────────────────────

class TestFetchSettlementMocked:
    def _mock_iem_response(self, temps=None) -> MagicMock:
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        resp.url = "http://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?station=KLGA"
        resp.text = _iem_csv(temps=temps or [70.0, 72.0, 75.0])
        return resp

    def test_iem_fallback_when_no_noaa_token(self, tmp_path, monkeypatch):
        """Without NOAA_CDO_TOKEN, falls through to IEM."""
        monkeypatch.delenv("NOAA_CDO_TOKEN", raising=False)
        conn, _ = _set_db_override(tmp_path)
        try:
            with patch("clients.nws_settlement.requests.get",
                       return_value=self._mock_iem_response([68.0, 72.0, 75.0])):
                result = fetch_settlement("NYC", "2026-06-15")
            assert result["actual_high_f"] == pytest.approx(75.0)
            assert result["station"] == "KLGA"
            assert result["source"] == "iem_asos"
        finally:
            _clear_db_override()

    def test_result_structure(self, tmp_path, monkeypatch):
        monkeypatch.delenv("NOAA_CDO_TOKEN", raising=False)
        conn, _ = _set_db_override(tmp_path)
        try:
            with patch("clients.nws_settlement.requests.get",
                       return_value=self._mock_iem_response()):
                result = fetch_settlement("NYC", "2026-06-15")
            assert "actual_high_f" in result
            assert "station" in result
            assert "source" in result
        finally:
            _clear_db_override()

    def test_cache_hit_skips_http(self, tmp_path, monkeypatch):
        """Cached result is returned without making an HTTP call."""
        monkeypatch.delenv("NOAA_CDO_TOKEN", raising=False)
        conn, _ = _set_db_override(tmp_path)
        try:
            # Pre-populate cache
            _save_cache("NYC", "2026-06-15", {
                "actual_high_f": 99.0, "station": "KLGA", "source_url": ""
            })
            with patch("clients.nws_settlement.requests.get") as mock_get:
                result = fetch_settlement("NYC", "2026-06-15")
            mock_get.assert_not_called()
            assert result["actual_high_f"] == pytest.approx(99.0)
            assert result["source"] == "cache"
        finally:
            _clear_db_override()

    def test_all_sources_fail_raises_settlement_error(self, tmp_path, monkeypatch):
        """If all HTTP sources fail, SettlementError is raised."""
        monkeypatch.delenv("NOAA_CDO_TOKEN", raising=False)
        conn, _ = _set_db_override(tmp_path)
        try:
            import requests as req
            with patch("clients.nws_settlement.requests.get",
                       side_effect=req.ConnectionError("timeout")):
                with pytest.raises(SettlementError):
                    fetch_settlement("NYC", "2026-06-15")
        finally:
            _clear_db_override()

    def test_openmeteo_fallback_when_iem_fails(self, tmp_path, monkeypatch):
        """When IEM fails, falls through to Open-Meteo historical archive."""
        monkeypatch.delenv("NOAA_CDO_TOKEN", raising=False)
        conn, _ = _set_db_override(tmp_path)
        try:
            import requests as req

            call_count = [0]
            def side_effect(*args, **kwargs):
                call_count[0] += 1
                if call_count[0] == 1:  # IEM fails
                    raise req.ConnectionError("IEM down")
                # Open-Meteo succeeds
                resp = MagicMock()
                resp.raise_for_status = MagicMock()
                resp.url = "http://archive-api.open-meteo.com/v1/archive"
                resp.json.return_value = {
                    "daily": {
                        "time": ["2026-06-15"],
                        "temperature_2m_max": [73.0],
                    }
                }
                return resp

            with patch("clients.nws_settlement.requests.get", side_effect=side_effect):
                result = fetch_settlement("NYC", "2026-06-15")
            assert result["actual_high_f"] == pytest.approx(73.0)
        finally:
            _clear_db_override()
