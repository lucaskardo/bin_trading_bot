"""
Comprehensive city-configuration consistency tests.

Verifies that every city in CITY_COORDS has:
  - A STATION_ICAO entry
  - A cluster assignment
  - Valid lat/lon coordinates
  - A STATION_MAP entry for settlement
  - A city-name pattern for Polymarket parsing
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from clients.weather import CITY_COORDS, STATION_ICAO
from clients.nws_settlement import STATION_MAP
from clients.polymarket_client import _CITY_PATTERNS
from strategies.value_entry import CORE_CITIES
from shared.params import PARAMS, get_cluster


ALL_CITIES = list(CITY_COORDS.keys())


class TestCityConfigConsistency:
    """Every city in CITY_COORDS must have all required config."""

    @pytest.mark.parametrize("city", ALL_CITIES)
    def test_city_has_station_icao(self, city):
        assert city in STATION_ICAO, f"{city} missing from STATION_ICAO"

    # Cities explicitly removed from cluster assignments (excluded from trading/VaR grouping)
    _CLUSTER_EXCLUDED = {"IST", "ANK"}

    @pytest.mark.parametrize("city", ALL_CITIES)
    def test_city_has_cluster(self, city):
        if city in self._CLUSTER_EXCLUDED:
            pytest.skip(f"{city} explicitly excluded from cluster assignments")
        cluster = get_cluster(city)
        assert cluster is not None, f"{city} has no cluster assignment"

    @pytest.mark.parametrize("city", ALL_CITIES)
    def test_city_coords_valid(self, city):
        lat, lon = CITY_COORDS[city]
        assert -90 <= lat <= 90, f"{city} lat {lat} out of range"
        assert -180 <= lon <= 180, f"{city} lon {lon} out of range"

    @pytest.mark.parametrize("city", ALL_CITIES)
    def test_city_has_station_map(self, city):
        assert city in STATION_MAP, f"{city} missing from STATION_MAP"

    def test_all_core_cities_have_coords(self):
        for city in CORE_CITIES:
            assert city in CITY_COORDS, f"CORE city {city} not in CITY_COORDS"

    def test_no_duplicate_coords(self):
        coords = list(CITY_COORDS.values())
        assert len(coords) == len(set(coords)), "Duplicate coordinates found"

    def test_total_city_count(self):
        assert len(ALL_CITIES) >= 34, f"Expected 34+ cities, got {len(ALL_CITIES)}"

    def test_station_icao_matches_station_map(self):
        """STATION_ICAO and STATION_MAP should agree on codes for shared cities."""
        for city in CITY_COORDS:
            if city in STATION_ICAO and city in STATION_MAP:
                assert STATION_ICAO[city] == STATION_MAP[city], (
                    f"{city}: STATION_ICAO={STATION_ICAO[city]} but STATION_MAP={STATION_MAP[city]}"
                )


class TestCelsiusConversion:
    """Polymarket uses °C for international cities, °F for US."""

    def test_c_to_f_basic(self):
        from clients.polymarket_client import _c_to_f
        assert _c_to_f(0) == 32.0
        assert _c_to_f(100) == 212.0
        assert _c_to_f(17) == 62.6
        assert _c_to_f(30) == 86.0
        assert _c_to_f(-5) == 23.0

    def test_celsius_above_market(self):
        """'17°C or higher' should parse to high_f=62.6"""
        from clients.polymarket_client import _extract_threshold
        mtype, high_f, low_f = _extract_threshold("Highest temperature 17°C or higher")
        assert mtype == "above"
        assert high_f == pytest.approx(62.6, abs=0.1)
        assert low_f is None

    def test_celsius_below_market(self):
        """'5°C or lower' should convert to °F"""
        from clients.polymarket_client import _extract_threshold
        mtype, high_f, low_f = _extract_threshold("Temperature 5°C or lower")
        assert mtype == "below"
        assert high_f == pytest.approx(41.0, abs=0.1)

    def test_celsius_range_market(self):
        """'5-10°C' should convert both bounds."""
        from clients.polymarket_client import _extract_threshold
        mtype, high_f, low_f = _extract_threshold("between 5 and 10°C")
        assert mtype == "band"
        assert high_f == pytest.approx(50.0, abs=0.1)
        assert low_f == pytest.approx(41.0, abs=0.1)

    def test_fahrenheit_unchanged(self):
        """'72°F or higher' should remain 72.0"""
        from clients.polymarket_client import _extract_threshold
        mtype, high_f, low_f = _extract_threshold("72°F or higher")
        assert mtype == "above"
        assert high_f == pytest.approx(72.0, abs=0.1)


class TestPolymarketParsing:
    """Test city name extraction from Polymarket question text."""

    CITY_QUESTIONS = [
        ("Highest temperature in Istanbul on March 31?", "IST"),
        ("Highest temperature in Tokyo on April 1?", "TYO"),
        ("Highest temperature in Hong Kong on March 30?", "HKG"),
        ("Highest temperature in Shanghai on March 28?", "SHA"),
        ("Highest temperature in Seoul on March 26?", "SEO"),
        ("Highest temperature in Taipei on April 2?", "TPE"),
        ("Highest temperature in Ankara on March 31?", "ANK"),
        ("Highest temperature in Auckland on April 1?", "AKL"),
        ("Highest temperature in Toronto on March 30?", "TOR"),
        ("Highest temperature in Wellington on March 29?", "WEL"),
        ("Highest temperature in Beijing on April 1?", "BEJ"),
        ("Highest temperature in Chongqing on March 31?", "CQG"),
        ("Highest temperature in Shenzhen on March 30?", "SZX"),
        ("Highest temperature in Wuhan on April 1?", "WUH"),
        ("Highest temperature in NYC on March 31?", "NYC"),
        ("Highest temperature in London on March 30?", "LON"),
        ("Highest temperature in Buenos Aires on March 28?", "BUE"),
        ("Highest temperature in Sao Paulo on March 29?", "SAO"),
    ]

    @pytest.mark.parametrize("question,expected_city", CITY_QUESTIONS)
    def test_city_extraction(self, question, expected_city):
        matched = None
        for pattern, code in _CITY_PATTERNS:
            if pattern.search(question):
                matched = code
                break
        assert matched == expected_city, (
            f"'{question}' → got {matched}, expected {expected_city}"
        )


class TestTimezoneOffsets:
    """Every tradeable city needs a timezone offset for settlement timing."""

    EXPECTED_OFFSETS = {
        "NYC": -5, "CHI": -6, "MIA": -5, "LA": -8, "SEA": -8,
        "DEN": -7, "PHI": -5, "PHX": -7,
        "TYO": 9, "HKG": 8, "SEO": 9, "SHA": 8,
        "LON": 0, "PAR": 1, "AKL": 12, "TOR": -5, "BUE": -3,
    }

    @pytest.mark.parametrize("city,expected_utc", list(EXPECTED_OFFSETS.items()))
    def test_offset_present(self, city, expected_utc):
        """_hours_to_settlement should not return None for known cities."""
        from strategies.value_entry import _hours_to_settlement
        # Use a future date so settlement hasn't passed
        result = _hours_to_settlement("2099-12-31", city)
        assert result is not None, f"{city} returned None from _hours_to_settlement"


class TestClusterCoverage:
    """All CORE_CITIES must belong to a cluster."""

    @pytest.mark.parametrize("city", sorted(CORE_CITIES))
    def test_core_city_in_cluster(self, city):
        cluster = get_cluster(city)
        assert cluster is not None, f"CORE city {city} not in any cluster"


class TestCelsiusMixedText:
    """°F thresholds must not be corrupted when description also mentions °C."""

    def test_fahrenheit_band_with_celsius_in_description(self):
        """'65-66°F' should stay 65-66°F even if description mentions °C."""
        from clients.polymarket_client import _extract_threshold
        # This simulates a market where question has °F but description has °C
        text = "Will Dallas reach 65-66°F on April 1? (equivalent to ~18-19°C)"
        mtype, high_f, low_f = _extract_threshold(text)
        assert mtype == "band"
        assert high_f == pytest.approx(66.0, abs=0.5), (
            f"65-66°F should parse to high_f≈66, got {high_f}. "
            f"Likely double-converted because description mentions °C."
        )
        assert low_f == pytest.approx(65.0, abs=0.5)

    def test_fahrenheit_above_with_celsius_in_description(self):
        """'70°F or higher' stays 70°F even when description references °C."""
        from clients.polymarket_client import _extract_threshold
        text = "70°F or higher (about 21°C)"
        mtype, high_f, low_f = _extract_threshold(text)
        assert mtype == "above"
        assert high_f == pytest.approx(70.0, abs=0.5), (
            f"70°F should not be converted, got {high_f}"
        )


class TestNoOpenPositionReentry:
    """generate_signals must not produce signals for tickers already held."""

    def test_open_ticker_skipped(self):
        """If a position is already open on a ticker, no signal should be generated."""
        import os, tempfile
        from datetime import datetime, timezone, timedelta
        from state.db import init_db
        from strategies.value_entry import ValueEntryStrategy
        from shared.types import ModelForecast
        from shared.params import PARAMS

        conn = init_db(Path(tempfile.mkdtemp()) / "test.db")
        conn.execute(
            "UPDATE portfolio SET bankroll=200, cash_available=200 WHERE id=1"
        )
        conn.commit()

        # Insert a fake open position for ticker "TEST_TICKER"
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            """INSERT INTO positions
               (prediction_id, strategy_name, market_id, ticker, city, target_date,
                high_f, market_type, exchange, side, entry_price, size_usd, status, opened_at,
                edge_at_entry)
               VALUES (NULL,'value_entry','TEST_TICKER','TEST_TICKER','NYC','2099-01-01',
                       70.0,'above','polymarket','NO',0.30,10.0,'OPENED',datetime('now'),
                       0.20)"""
        )
        conn.execute("PRAGMA foreign_keys = ON")
        conn.commit()

        td = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
        market = {
            "id": "TEST_TICKER", "ticker": "TEST_TICKER", "city": "NYC",
            "target_date": td, "market_type": "above",
            "high_f": 70.0, "low_f": None, "market_price": 0.30,
            "exchange": "polymarket", "open_interest": 500, "spread": 0.05,
        }
        forecasts = [ModelForecast(
            model_name="GFS", city="NYC", target_date=td,
            predicted_high_f=50.0, run_id="test",
            publish_time=datetime.now(timezone.utc).isoformat(),
            source_url="test://",
            fetched_at=datetime.now(timezone.utc).isoformat(),
        )]
        strategy = ValueEntryStrategy()
        sigs = strategy.generate_signals([market], forecasts, conn=conn, params=PARAMS)
        ticker_sigs = [s for s in sigs if s.ticker == "TEST_TICKER"]
        assert len(ticker_sigs) == 0, (
            "Should not generate a signal for TEST_TICKER — pyramid gate requires "
            "edge >= 2× entry edge (0.40), but scenario edge is ~0.29"
        )


class TestInternationalSignalGeneration:
    """International Celsius market should produce valid signals."""

    def test_istanbul_no_signal(self):
        """IST is excluded from CORE_CITIES — no signals should be generated for IST."""
        import os, tempfile
        from datetime import datetime, timezone, timedelta
        from state.db import init_db
        from strategies.value_entry import ValueEntryStrategy, CORE_CITIES
        from shared.types import ModelForecast
        from shared.params import PARAMS

        # IST is excluded from core trading (MAE too high)
        assert "IST" not in CORE_CITIES, "IST should not be in CORE_CITIES (excluded)"

        conn = init_db(Path(tempfile.mkdtemp()) / "test.db")
        conn.execute("UPDATE portfolio SET bankroll=200, cash_available=200 WHERE id=1")
        conn.commit()

        td = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
        market = {
            "id": "IST_TEST", "ticker": "IST_TEST", "city": "IST",
            "target_date": td, "market_type": "above",
            "high_f": 59.0, "low_f": None, "market_price": 0.70,
            "exchange": "polymarket", "open_interest": 500, "spread": 0.05,
        }
        forecasts = [ModelForecast(
            model_name="GFS", city="IST", target_date=td,
            predicted_high_f=50.0, run_id="test",
            publish_time=datetime.now(timezone.utc).isoformat(),
            source_url="test://",
            fetched_at=datetime.now(timezone.utc).isoformat(),
        )]
        strategy = ValueEntryStrategy()
        sigs = strategy.generate_signals([market], forecasts, conn=conn, params=PARAMS)
        assert len(sigs) == 0, (
            "IST is excluded from CORE_CITIES — should generate no signals at all"
        )
