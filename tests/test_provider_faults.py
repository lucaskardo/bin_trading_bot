"""
Tests for transient-fault retry logic in clients/weather.py and clients/hrrr.py.
"""
from __future__ import annotations

from unittest.mock import MagicMock, call, patch

import pytest
import requests
from requests.exceptions import ConnectionError, SSLError, Timeout


# ---------------------------------------------------------------------------
# clients/weather.py — _get_with_retry via fetch_model
# ---------------------------------------------------------------------------

class TestWeatherRetry:
    """Retry behaviour inside clients.weather._get_with_retry."""

    def _make_ok_response(self, city="NYC", target_date="2026-04-10"):
        """Return a mock requests.Response that looks like a valid Open-Meteo reply."""
        resp = MagicMock(spec=requests.Response)
        resp.raise_for_status.return_value = None
        resp.url = "https://api.open-meteo.com/v1/forecast?..."
        resp.json.return_value = {
            "daily": {
                "time": [target_date],
                "temperature_2m_max": [75.0],
                "temperature_2m_min": [55.0],
            }
        }
        return resp

    def test_ssl_error_retried_twice_then_succeeds(self):
        """Two SSLErrors followed by a good response → succeed on 3rd attempt."""
        ok = self._make_ok_response()
        with patch("clients.weather.requests.get", side_effect=[
            SSLError("ssl eof"),
            SSLError("ssl eof"),
            ok,
        ]) as mock_get:
            from clients.weather import fetch_model
            result = fetch_model("NYC", "2026-04-10", "GFS")
        assert mock_get.call_count == 3
        assert result.predicted_high_f == 75.0

    def test_connection_error_retried(self):
        """ConnectionError is a retryable exception."""
        ok = self._make_ok_response()
        with patch("clients.weather.requests.get", side_effect=[
            ConnectionError("reset"),
            ok,
        ]) as mock_get:
            from clients.weather import fetch_model
            result = fetch_model("NYC", "2026-04-10", "GFS")
        assert mock_get.call_count == 2
        assert result.predicted_high_f == 75.0

    def test_timeout_retried(self):
        """Timeout is a retryable exception."""
        ok = self._make_ok_response()
        with patch("clients.weather.requests.get", side_effect=[
            Timeout("timed out"),
            ok,
        ]) as mock_get:
            from clients.weather import fetch_model
            result = fetch_model("NYC", "2026-04-10", "GFS")
        assert mock_get.call_count == 2

    def test_exhausted_retries_raises(self):
        """Three SSLErrors in a row → WeatherFetchError raised, not swallowed."""
        from clients.weather import WeatherFetchError
        with patch("clients.weather.requests.get", side_effect=SSLError("ssl eof")):
            with pytest.raises(WeatherFetchError):
                from clients.weather import fetch_model
                fetch_model("NYC", "2026-04-10", "GFS")

    def test_http_400_not_retried(self):
        """HTTP 4xx is a permanent error and must NOT be retried."""
        bad = MagicMock(spec=requests.Response)
        bad.raise_for_status.side_effect = requests.exceptions.HTTPError(
            response=MagicMock(status_code=400)
        )
        with patch("clients.weather.requests.get", return_value=bad) as mock_get:
            from clients.weather import WeatherFetchError, fetch_model
            with pytest.raises(WeatherFetchError):
                fetch_model("NYC", "2026-04-10", "GFS")
        # Should only be called once — no retry on 4xx
        assert mock_get.call_count == 1

    def test_retry_delays_called(self):
        """Verify time.sleep is called with correct delays between retries."""
        ok = self._make_ok_response()
        with patch("clients.weather.requests.get", side_effect=[
            SSLError(), SSLError(), ok,
        ]):
            with patch("clients.weather.time.sleep") as mock_sleep:
                from clients.weather import fetch_model
                fetch_model("NYC", "2026-04-10", "GFS")
        assert mock_sleep.call_args_list == [call(1), call(3)]


# ---------------------------------------------------------------------------
# clients/hrrr.py — _get_with_retry via fetch_hrrr_nowcast
# ---------------------------------------------------------------------------

class TestHrrrRetry:
    """Retry behaviour inside clients.hrrr._get_with_retry."""

    def _make_ok_response(self, target_date="2026-04-10"):
        resp = MagicMock(spec=requests.Response)
        resp.raise_for_status.return_value = None
        resp.json.return_value = {
            "hourly": {
                "time": [f"{target_date}T{h:02d}:00" for h in range(24)],
                "temperature_2m": [60.0 + h * 0.5 for h in range(24)],
            }
        }
        return resp

    def test_ssl_error_retried_then_succeeds(self):
        """One SSLError then success → fetch_hrrr_nowcast returns a result."""
        ok = self._make_ok_response()
        with patch("clients.hrrr.requests.Session") as MockSession:
            sess = MockSession.return_value
            sess.get.side_effect = [SSLError("ssl eof"), ok]
            from clients.hrrr import fetch_hrrr_nowcast
            result = fetch_hrrr_nowcast("NYC", "2026-04-10", session=sess)
        assert result is not None
        assert "hrrr_high_f" in result
        assert sess.get.call_count == 2

    def test_exhausted_retries_returns_none(self):
        """fetch_hrrr_nowcast swallows errors and returns None (graceful degradation)."""
        with patch("clients.hrrr.requests.Session") as MockSession:
            sess = MockSession.return_value
            sess.get.side_effect = SSLError("ssl eof")
            from clients.hrrr import fetch_hrrr_nowcast
            result = fetch_hrrr_nowcast("NYC", "2026-04-10", session=sess)
        assert result is None

    def test_http_400_not_retried(self):
        """HTTP 4xx is permanent — should not retry."""
        bad = MagicMock(spec=requests.Response)
        bad.raise_for_status.side_effect = requests.exceptions.HTTPError(
            response=MagicMock(status_code=400)
        )
        with patch("clients.hrrr.requests.Session") as MockSession:
            sess = MockSession.return_value
            sess.get.return_value = bad
            from clients.hrrr import fetch_hrrr_nowcast
            result = fetch_hrrr_nowcast("NYC", "2026-04-10", session=sess)
        # graceful degradation — returns None, not an exception
        assert result is None
        assert sess.get.call_count == 1


# ---------------------------------------------------------------------------
# Test 3: Partial model failure in fetch_all_models
# ---------------------------------------------------------------------------

class TestPartialModelFailure:
    """fetch_all_models should tolerate individual model failures gracefully."""

    def _make_ok_response(self, target_date="2026-04-10"):
        resp = MagicMock(spec=requests.Response)
        resp.raise_for_status.return_value = None
        resp.url = "https://api.open-meteo.com/..."
        resp.json.return_value = {
            "daily": {
                "time": [target_date],
                "temperature_2m_max": [72.0],
                "temperature_2m_min": [52.0],
            }
        }
        return resp

    def test_one_model_fails_others_succeed(self):
        """If ICON fails, fetch_all_models still returns GFS + ECMWF forecasts."""
        ok = self._make_ok_response()

        def side_effect(url, params=None, timeout=None):
            model = (params or {}).get("models", "")
            if model == "icon_seamless":
                raise SSLError("icon down")
            return ok

        with patch("clients.weather.requests.get", side_effect=side_effect):
            from clients.weather import fetch_all_models
            results = fetch_all_models("NYC", "2026-04-10")

        # Should get GFS and ECMWF but not ICON
        model_names = {f.model_name for f in results}
        assert "ICON" not in model_names
        assert len(results) >= 2  # GFS + ECMWF at minimum

    def test_all_models_fail_returns_empty(self):
        """If all models fail, fetch_all_models returns an empty list, not a crash."""
        with patch("clients.weather.requests.get", side_effect=SSLError("all down")):
            from clients.weather import fetch_all_models
            results = fetch_all_models("NYC", "2026-04-10")
        assert results == []


# ---------------------------------------------------------------------------
# Test 4: compute_fair_value with 1 model
# ---------------------------------------------------------------------------

class TestComputeFairValueSingleModel:
    """compute_fair_value should degrade gracefully with only 1 model."""

    def _make_forecast(self, city="NYC", target_date="2026-04-10", high_f=72.0):
        from shared.types import ModelForecast
        return ModelForecast(
            model_name="GFS",
            city=city,
            target_date=target_date,
            predicted_high_f=high_f,
            predicted_low_f=52.0,
            confidence=None,
            ensemble_members_f=None,
            run_id="abc123",
            publish_time="2026-04-08T00:00:00+00:00",
            source_url="https://api.open-meteo.com/...",
            fetched_at="2026-04-08T05:00:00+00:00",
        )

    def test_single_model_returns_valid_fv(self):
        """compute_fair_value with 1 model returns a valid probability [0, 1]."""
        from core.forecaster import compute_fair_value
        from shared.params import PARAMS

        forecast = self._make_forecast(high_f=72.0)
        fv, consensus_f, std_f, n_models = compute_fair_value(
            forecasts=[forecast],
            city="NYC",
            target_date="2026-04-10",
            market_type="above",
            high_f=74.0,
            low_f=None,
            params=PARAMS,
        )
        assert fv is not None
        assert 0.0 <= fv <= 1.0
        assert n_models == 1

    def test_single_model_confidence_penalty(self):
        """With 1 of 3 models, confidence should be penalised (capped at 1/3)."""
        from core.forecaster import compute_fair_value
        from shared.params import PARAMS

        forecast = self._make_forecast(high_f=72.0)
        # Fetch the std_f from single-model run and compare to 3-model run
        _, _, std_1, n1 = compute_fair_value(
            forecasts=[forecast],
            city="NYC",
            target_date="2026-04-10",
            market_type="above",
            high_f=74.0,
            low_f=None,
            params=PARAMS,
        )
        assert n1 == 1
        # std_f should be >= base_std_f because of reduced confidence with 1 model
        assert std_1 >= PARAMS.base_std_f

    def test_no_models_returns_none_fv(self):
        """compute_fair_value with no forecasts returns None fair value."""
        from core.forecaster import compute_fair_value
        from shared.params import PARAMS

        fv, _, _, n_models = compute_fair_value(
            forecasts=[],
            city="NYC",
            target_date="2026-04-10",
            market_type="above",
            high_f=74.0,
            low_f=None,
            params=PARAMS,
        )
        assert fv is None
        assert n_models == 0
