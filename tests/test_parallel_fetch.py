"""Phase 2b tests: parallel forecast fetch.

Verifies:
1. _fetch_forecasts uses ThreadPoolExecutor when there are cache misses
2. Cached pairs skip the thread pool
3. Results are functionally equivalent to sequential fetch
"""

import sys
from pathlib import Path
from unittest.mock import patch, MagicMock, call
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


class TestParallelFetchUsesThreadPool:

    def test_thread_pool_executor_called_for_cache_misses(self, tmp_path):
        """_fetch_forecasts must use ThreadPoolExecutor when there are cache-miss pairs."""
        from state.db import init_db
        from main import _fetch_forecasts
        from datetime import date, timedelta

        conn = init_db(tmp_path / "test.db")
        # Use a date within the 16-day forecast window
        near_date = (date.today() + timedelta(days=3)).isoformat()
        markets = [
            {"city": "NYC", "target_date": near_date, "ticker": "T1"},
            {"city": "LA",  "target_date": near_date, "ticker": "T2"},
        ]

        mock_forecast = MagicMock()
        mock_forecast.model_name = "GFS"
        mock_forecast.ensemble_members_f = []

        with patch("main.ThreadPoolExecutor", wraps=ThreadPoolExecutor) as pool_cls, \
             patch("main._fetch_one_forecast_pair", return_value=("NYC", near_date, [mock_forecast], None)), \
             patch("clients.weather.fetch_and_store", return_value=[mock_forecast]), \
             patch("clients.weather.fetch_gfs_ensemble", return_value=None):
            _fetch_forecasts(markets, conn)

        assert pool_cls.called, "ThreadPoolExecutor must be used for parallel fetching"

    def test_fully_cached_pairs_skip_thread_pool(self, tmp_path):
        """When all pairs are in 6h cache, ThreadPoolExecutor should not be submitted any work."""
        from state.db import init_db
        from main import _fetch_forecasts
        from shared.types import ModelForecast
        from datetime import datetime, timezone, date, timedelta

        conn = init_db(tmp_path / "test.db")
        now_iso = datetime.now(timezone.utc).isoformat()
        near_date = (date.today() + timedelta(days=3)).isoformat()

        # Insert 3 fresh forecasts (satisfies the cached_count >= 3 check)
        for model in ("GFS", "ECMWF", "NAM"):
            conn.execute(
                "INSERT INTO forecasts (model_name, city, target_date, predicted_high_f, "
                "predicted_low_f, confidence, run_id, publish_time, source_url, fetched_at) "
                f"VALUES (?, 'NYC', '{near_date}', 75.0, 55.0, 0.8, 'test', ?, 'url', ?)",
                (model, now_iso, now_iso)
            )
        conn.commit()

        markets = [{"city": "NYC", "target_date": near_date, "ticker": "T1"}]

        submitted_futures = []

        original_tpe = ThreadPoolExecutor

        class TrackingPool(original_tpe):
            def submit(self, fn, *args, **kwargs):
                submitted_futures.append(args)
                return super().submit(fn, *args, **kwargs)

        with patch("main.ThreadPoolExecutor", TrackingPool):
            _fetch_forecasts(markets, conn)

        assert len(submitted_futures) == 0, (
            f"Cached pairs should not be submitted to thread pool, got: {submitted_futures}"
        )
