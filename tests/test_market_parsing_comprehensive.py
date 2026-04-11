"""
Phase 3a — Comprehensive market parsing tests filling gaps in test_kalshi_client.py
and test_polymarket_client.py.

Tests cover: Celsius conversion, Polymarket outcome formats (or higher/or lower/range),
_extract_threshold edge cases, _parse_market integration, _parse_kalshi_date edge cases,
_parse_ticker edge cases, price field priority in Kalshi, city mapping edge cases.
"""

from __future__ import annotations

import pytest

from clients.kalshi_client import (
    _parse_ticker,
    _parse_kalshi_date,
    _parse_market as kalshi_parse_market,
)
from clients.polymarket_client import (
    _extract_city,
    _extract_date,
    _extract_threshold,
    _c_to_f,
    _parse_market as poly_parse_market,
)


# ─────────────────────────────────────────────────────────────────────────────
# Celsius conversion
# ─────────────────────────────────────────────────────────────────────────────

class TestCelsiusConversion:
    def test_freezing(self):
        assert _c_to_f(0.0) == pytest.approx(32.0, abs=0.1)

    def test_boiling(self):
        assert _c_to_f(100.0) == pytest.approx(212.0, abs=0.1)

    def test_body_temp(self):
        assert _c_to_f(37.0) == pytest.approx(98.6, abs=0.1)

    def test_negative(self):
        assert _c_to_f(-40.0) == pytest.approx(-40.0, abs=0.1)

    def test_typical_hot_day(self):
        # 35°C → 95°F
        assert _c_to_f(35.0) == pytest.approx(95.0, abs=0.1)


# ─────────────────────────────────────────────────────────────────────────────
# _extract_threshold() — Polymarket outcome formats
# ─────────────────────────────────────────────────────────────────────────────

class TestExtractThresholdPolymarketFormats:
    def test_or_higher_fahrenheit(self):
        mtype, high_f, low_f = _extract_threshold("68°F or higher")
        assert mtype == "above"
        assert high_f == pytest.approx(68.0)
        assert low_f is None

    def test_or_lower_fahrenheit(self):
        mtype, high_f, low_f = _extract_threshold("50°F or lower")
        assert mtype == "below"
        assert high_f == pytest.approx(50.0)

    def test_range_fahrenheit(self):
        mtype, high_f, low_f = _extract_threshold("65-70°F")
        assert mtype == "band"
        assert high_f == pytest.approx(70.0)
        assert low_f == pytest.approx(65.0)

    def test_celsius_or_higher_converts(self):
        """17°C or higher → ~62.6°F."""
        mtype, high_f, low_f = _extract_threshold("17°C or higher")
        assert mtype == "above"
        assert high_f == pytest.approx(_c_to_f(17.0), abs=0.2)

    def test_celsius_or_lower_converts(self):
        mtype, high_f, low_f = _extract_threshold("5°C or lower")
        assert mtype == "below"
        assert high_f == pytest.approx(_c_to_f(5.0), abs=0.2)

    def test_generic_above_keyword(self):
        mtype, high_f, _ = _extract_threshold("Will the high exceed 72 degrees?")
        assert mtype == "above"
        assert high_f == pytest.approx(72.0)

    def test_generic_below_keyword(self):
        mtype, high_f, _ = _extract_threshold("Will it stay below 40°F?")
        assert mtype == "below"
        assert high_f == pytest.approx(40.0)

    def test_band_between_and(self):
        mtype, high_f, low_f = _extract_threshold("between 65 and 70°F")
        assert mtype == "band"
        assert high_f == pytest.approx(70.0)
        assert low_f == pytest.approx(65.0)

    def test_no_threshold_returns_above_none(self):
        mtype, high_f, low_f = _extract_threshold("Will it be warm tomorrow?")
        assert mtype == "above"
        assert high_f is None

    def test_decimal_threshold(self):
        mtype, high_f, _ = _extract_threshold("above 72.5°F")
        assert mtype == "above"
        assert high_f == pytest.approx(72.5)


# ─────────────────────────────────────────────────────────────────────────────
# _extract_date() — all patterns
# ─────────────────────────────────────────────────────────────────────────────

class TestExtractDatePatterns:
    def test_iso_format(self):
        assert _extract_date("market for 2026-06-15") == "2026-06-15"

    def test_natural_with_year(self):
        result = _extract_date("Will the high on March 13, 2026 exceed 68°F?")
        assert result == "2026-03-13"

    def test_natural_no_comma(self):
        result = _extract_date("high on June 5 2026")
        assert result == "2026-06-05"

    def test_no_year_on_format(self):
        """'on March 15' format → uses current year."""
        from datetime import date
        result = _extract_date("NYC high on March 15")
        assert result is not None
        assert result.endswith("-03-15")
        assert result.startswith(str(date.today().year))

    def test_no_date_returns_none(self):
        assert _extract_date("No date here at all") is None


# ─────────────────────────────────────────────────────────────────────────────
# _extract_city() — pattern matching
# ─────────────────────────────────────────────────────────────────────────────

class TestExtractCityPatterns:
    def test_tokyo(self):
        assert _extract_city("Tokyo high temperature") == "TYO"

    def test_london(self):
        assert _extract_city("London weather market") == "LON"

    def test_paris(self):
        assert _extract_city("Paris climate") == "PAR"

    def test_case_insensitive_chicago(self):
        assert _extract_city("CHICAGO will be cold") == "CHI"

    def test_unknown_returns_none(self):
        assert _extract_city("Unknown City XYZ") is None

    def test_hong_kong(self):
        assert _extract_city("Hong Kong high 2026") == "HKG"


# ─────────────────────────────────────────────────────────────────────────────
# _parse_kalshi_date() — edge cases
# ─────────────────────────────────────────────────────────────────────────────

class TestParseKalshiDateEdgeCases:
    def test_feb(self):
        assert _parse_kalshi_date("26FEB28") == "2026-02-28"

    def test_june(self):
        assert _parse_kalshi_date("26JUN15") == "2026-06-15"

    def test_december(self):
        assert _parse_kalshi_date("26DEC31") == "2026-12-31"

    def test_single_digit_day(self):
        assert _parse_kalshi_date("26JAN01") == "2026-01-01"

    def test_invalid_month_returns_none(self):
        assert _parse_kalshi_date("26ZZZ15") is None

    def test_empty_string_returns_none(self):
        assert _parse_kalshi_date("") is None

    def test_short_string_returns_none(self):
        assert _parse_kalshi_date("26MA") is None


# ─────────────────────────────────────────────────────────────────────────────
# _parse_ticker() — Kalshi ticker parsing edge cases
# ─────────────────────────────────────────────────────────────────────────────

class TestParseTickerEdgeCases:
    def test_above_no_subtitle(self):
        date, mtype, high, low = _parse_ticker("KXHIGHNY-26JUN15-T75", "")
        assert date == "2026-06-15"
        assert mtype == "above"
        assert high == pytest.approx(75.0)

    def test_below_from_subtitle(self):
        date, mtype, high, low = _parse_ticker(
            "KXHIGHNY-26JUN15-T68", "Will temp be below 68°F?"
        )
        assert mtype == "below"
        assert high == pytest.approx(68.0)

    def test_band_market(self):
        date, mtype, high, low = _parse_ticker("KXHIGHNY-26JUN15-B65T70", "")
        assert mtype == "band"
        assert high == pytest.approx(70.0)
        assert low == pytest.approx(65.0)

    def test_decimal_threshold(self):
        date, mtype, high, _ = _parse_ticker("KXHIGHNY-26JUN15-T68.5", "")
        assert high == pytest.approx(68.5)

    def test_invalid_ticker_all_none(self):
        date, mtype, high, low = _parse_ticker("INVALIDTICKER", "")
        assert date is None

    def test_different_series(self):
        """Non-NY series (e.g., CHI) parsed correctly."""
        date, mtype, high, _ = _parse_ticker("KXHIGHCHI-26APR20-T60", "")
        assert date == "2026-04-20"
        assert high == pytest.approx(60.0)


# ─────────────────────────────────────────────────────────────────────────────
# kalshi_parse_market() — full integration
# ─────────────────────────────────────────────────────────────────────────────

class TestKalshiParseMarketIntegration:
    def _raw(self, ticker="KXHIGHNY-26JUN15-T75",
             yes_bid_dollars=None, yes_ask_dollars=None,
             yes_bid=None, yes_ask=None,
             open_interest=500, subtitle=""):
        raw = {"ticker": ticker, "subtitle": subtitle,
               "open_interest": open_interest, "volume": 1000}
        if yes_bid_dollars is not None:
            raw["yes_bid_dollars"] = yes_bid_dollars
        if yes_ask_dollars is not None:
            raw["yes_ask_dollars"] = yes_ask_dollars
        if yes_bid is not None:
            raw["yes_bid"] = yes_bid
        if yes_ask is not None:
            raw["yes_ask"] = yes_ask
        return raw

    def test_dollars_fields_preferred_over_cents(self):
        raw = self._raw(yes_bid_dollars=0.55, yes_ask_dollars=0.57,
                        yes_bid=40, yes_ask=45)
        result = kalshi_parse_market(raw, "NYC")
        assert result is not None
        # dollars ask (0.57) preferred over cents ask (0.45)
        assert result["market_price"] == pytest.approx(0.57, abs=0.01)

    def test_market_price_clamped_between_01_and_099(self):
        raw = self._raw(yes_ask_dollars=0.001)
        result = kalshi_parse_market(raw, "NYC")
        assert result is not None
        assert result["market_price"] >= 0.01

    def test_market_price_fallback_to_05_when_no_price(self):
        raw = self._raw()  # no price fields
        result = kalshi_parse_market(raw, "NYC")
        assert result is not None
        assert result["market_price"] == pytest.approx(0.50)

    def test_invalid_ticker_returns_none(self):
        raw = {"ticker": "GARBAGE", "subtitle": "", "open_interest": 100}
        assert kalshi_parse_market(raw, "NYC") is None

    def test_all_required_fields_present(self):
        raw = self._raw(yes_ask_dollars=0.45)
        result = kalshi_parse_market(raw, "NYC")
        assert result is not None
        for field in ["id", "ticker", "city", "target_date", "market_type",
                      "high_f", "market_price", "exchange", "open_interest"]:
            assert field in result, f"Missing field: {field}"

    def test_band_market_has_low_f(self):
        raw = self._raw(ticker="KXHIGHNY-26JUN15-B65T70", yes_ask_dollars=0.35)
        result = kalshi_parse_market(raw, "NYC")
        assert result is not None
        assert result["market_type"] == "band"
        assert result["low_f"] == pytest.approx(65.0)
        assert result["high_f"] == pytest.approx(70.0)


# ─────────────────────────────────────────────────────────────────────────────
# poly_parse_market() — full integration with event dict
# ─────────────────────────────────────────────────────────────────────────────

class TestPolymarketParseMarketIntegration:
    def _event(self, title="New York City high temperature on June 15, 2026") -> dict:
        return {"title": title, "description": ""}

    def _market(self, question="Will NYC high exceed 75°F on June 15, 2026?",
                yes_price="0.40", outcome_prices=None, token_id=None,
                description="") -> dict:
        return {
            "question": question,
            "description": description,
            "outcomePrices": outcome_prices or [yes_price, str(1 - float(yes_price))],
            "clobTokenIds": [token_id or "tok_yes", "tok_no"],
            "active": True,
            "closed": False,
            "groupItemTitle": None,
        }

    def test_valid_market_parsed_successfully(self):
        event = self._event()
        market = self._market()
        result = poly_parse_market(market, event)
        assert result is not None

    def test_city_extracted_from_event(self):
        event = self._event("New York City weather market")
        market = self._market()
        result = poly_parse_market(market, event)
        assert result is not None
        assert result["city"] == "NYC"

    def test_unknown_city_skipped(self):
        event = self._event("Unknown City XYZ weather market June 15, 2026")
        market = self._market(
            question="Will the high exceed 75°F on June 15, 2026?"  # no city in question
        )
        result = poly_parse_market(market, event)
        assert result is None

    def test_market_price_from_outcome_prices(self):
        event = self._event()
        market = self._market(yes_price="0.65")
        result = poly_parse_market(market, event)
        assert result is not None
        assert result["market_price"] == pytest.approx(0.65, abs=0.01)

    def test_celsius_threshold_converted(self):
        event = self._event("Tokyo high temperature")
        market = self._market(
            question="Will Tokyo exceed 35°C on June 15, 2026?",
            yes_price="0.50",
        )
        result = poly_parse_market(market, event)
        if result is not None:
            # 35°C = 95°F
            assert result["high_f"] == pytest.approx(_c_to_f(35.0), abs=1.0)

    def test_all_required_fields_present(self):
        event = self._event()
        market = self._market()
        result = poly_parse_market(market, event)
        assert result is not None
        for field in ["city", "target_date", "market_type", "market_price",
                      "exchange", "high_f"]:
            assert field in result, f"Missing field: {field}"

    def test_exchange_is_polymarket(self):
        event = self._event()
        market = self._market()
        result = poly_parse_market(market, event)
        if result is not None:
            assert result["exchange"] == "polymarket"

    def test_non_temperature_contract_is_skipped(self):
        event = self._event("New York City weather market on May 1, 2026")
        market = self._market(
            question="Will New York City get 0.1 inches of rain on May 1, 2026?",
            yes_price="0.60",
        )
        result = poly_parse_market(market, event)
        assert result is None

    def test_snowfall_first_market_is_skipped(self):
        event = self._event("Where will it snow first?")
        market = self._market(
            question="Will Chicago record the first snowfall?",
            yes_price="0.01",
            description=(
                "This market will resolve according to the first listed city that records "
                "a daily snowfall of at least 0.1 inches. If no qualifying snowfall occurs "
                "by May 1, 2026, 11:59 PM ET, this market resolves to Other. "
                "Relevant locations include Central Park (New York City), Detroit, Chicago "
                "O'Hare, and St. Louis."
            ),
        )
        result = poly_parse_market(market, event)
        assert result is None
