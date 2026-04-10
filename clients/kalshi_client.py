"""
Kalshi market data client.

Fetches live weather markets from the Kalshi public API (no auth required
for read endpoints). Normalises markets to the bot's standard dict format.

Hierarchy: Series → Events → Markets

Supported series (US temperature highs):
    KXHIGHNY, KXHIGHCHI, KXHIGHLA, KXHIGHDC,
    KXHIGHSF, KXHIGHHOU, KXHIGHMIA, KXHIGHBOS
"""

from __future__ import annotations

import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Optional

import requests
from runtime.repo_env import load_repo_env, require_identity_vars

KALSHI_BASE = "https://trading-api.kalshi.com/trade-api/v2"

# Track whether we've already warned about missing credentials (log once, not every series)
_kalshi_no_creds_warned = False


def _kalshi_auth_headers(method: str, path: str) -> dict[str, str] | None:
    """
    Generate RSA-PSS auth headers for Kalshi API requests.
    Returns None (with a one-time warning) if credentials are missing.
    """
    global _kalshi_no_creds_warned
    import os, base64, time as _time
    status = load_repo_env()
    try:
        require_identity_vars(
            ("KALSHI_KEY_ID", "KALSHI_PRIVATE_KEY_PATH"),
            context="Kalshi API access",
            status=status,
        )
    except RuntimeError as exc:
        if not _kalshi_no_creds_warned:
            print(f"[kalshi] {exc}. Skipping Kalshi.", file=sys.stderr)
            _kalshi_no_creds_warned = True
        return None
    key_id = os.environ.get("KALSHI_KEY_ID", "")
    pk_path = os.environ.get("KALSHI_PRIVATE_KEY_PATH", "")
    try:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives import hashes
        with open(pk_path, "rb") as f:
            private_key = load_pem_private_key(f.read(), password=None)
        timestamp_ms = str(int(_time.time() * 1000))
        message = f"{timestamp_ms}{method.upper()}{path}"
        signature = private_key.sign(
            message.encode("utf-8"),
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        return {
            "KALSHI-ACCESS-KEY": key_id,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("utf-8"),
            "KALSHI-ACCESS-TIMESTAMP": timestamp_ms,
        }
    except Exception as exc:
        if not _kalshi_no_creds_warned:
            print(f"[kalshi] Auth header generation failed: {exc}. Skipping Kalshi.", file=sys.stderr)
            _kalshi_no_creds_warned = True
        return None


WEATHER_SERIES = [
    # Daily HIGH temperature series
    "KXHIGHNY", "KXHIGHCHI", "KXHIGHLA", "KXHIGHDC",
    "KXHIGHSF", "KXHIGHHOU", "KXHIGHMIA", "KXHIGHBOS",
    # Daily LOW temperature series (doubles market universe)
    "KXLOWNY", "KXLOWCHI", "KXLOWLA", "KXLOWDC",
    "KXLOWSF", "KXLOWHOU", "KXLOWMIA", "KXLOWBOS",
]

SERIES_CITY: dict[str, str] = {
    # HIGH series
    "KXHIGHNY":  "NYC",
    "KXHIGHCHI": "CHI",
    "KXHIGHLA":  "LA",
    "KXHIGHDC":  "DC",
    "KXHIGHSF":  "SF",
    "KXHIGHHOU": "HOU",
    "KXHIGHMIA": "MIA",
    "KXHIGHBOS": "BOS",
    # LOW series
    "KXLOWNY":   "NYC",
    "KXLOWCHI":  "CHI",
    "KXLOWLA":   "LA",
    "KXLOWDC":   "DC",
    "KXLOWSF":   "SF",
    "KXLOWHOU":  "HOU",
    "KXLOWMIA":  "MIA",
    "KXLOWBOS":  "BOS",
}

# Maps each series to the temperature metric it measures: "high" or "low".
# Used by compute_fair_value to select the right ModelForecast field.
SERIES_TEMP_METRIC: dict[str, str] = {
    # HIGH series → use predicted_high_f
    "KXHIGHNY": "high", "KXHIGHCHI": "high", "KXHIGHLA": "high", "KXHIGHDC": "high",
    "KXHIGHSF": "high", "KXHIGHHOU": "high", "KXHIGHMIA": "high", "KXHIGHBOS": "high",
    # LOW series → use predicted_low_f
    "KXLOWNY":  "low",  "KXLOWCHI":  "low",  "KXLOWLA":  "low",  "KXLOWDC":  "low",
    "KXLOWSF":  "low",  "KXLOWHOU":  "low",  "KXLOWMIA":  "low", "KXLOWBOS":  "low",
}

# Matches: KXHIGHNY-26MAR13-T68  or  KXHIGHNY-26MAR13-B65T66
_TICKER_RE = re.compile(
    r"(?P<series>[A-Z]+)-(?P<date>\d{2}[A-Z]{3}\d{2})-"
    r"(?:T(?P<threshold>\d+(?:\.\d+)?)"
    r"|B(?P<low>\d+(?:\.\d+)?)T(?P<high>\d+(?:\.\d+)?))"
)
_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
# Subtitle patterns for band markets: "65 to 66 degrees" or "above 68 degrees"
_BAND_RE = re.compile(r"(\d+(?:\.\d+)?)\s+to\s+(\d+(?:\.\d+)?)")
_ABOVE_RE = re.compile(r"above\s+(\d+(?:\.\d+)?)", re.IGNORECASE)
_BELOW_RE = re.compile(r"below\s+(\d+(?:\.\d+)?)", re.IGNORECASE)


def fetch_all_weather_markets(
    session: Optional[requests.Session] = None,
    timeout: int = 10,
) -> list[dict[str, Any]]:
    """
    Fetch all open Kalshi weather markets and return normalised market dicts.

    Uses the official Kalshi v2 /markets endpoint with series_ticker filter:
      GET /markets?series_ticker=KXHIGHNY&status=open

    Each dict contains:
        id, ticker, city, target_date, market_type (above/below/band),
        high_f, low_f, market_price (0-1), exchange, volume, open_interest
    """
    # Check credentials up front — skip entirely if unavailable
    test_headers = _kalshi_auth_headers("GET", "/trade-api/v2/markets")
    if test_headers is None:
        return []

    s = session or requests.Session()
    markets: list[dict[str, Any]] = []

    for series_ticker in WEATHER_SERIES:
        city = SERIES_CITY.get(series_ticker)
        if not city:
            continue
        try:
            raw_markets = _fetch_markets_for_series(s, series_ticker, timeout)
            for m in raw_markets:
                if m.get("status") != "open":
                    continue
                parsed = _parse_market(m, city)
                if parsed:
                    markets.append(parsed)
        except Exception as exc:
            print(f"[kalshi] error fetching {series_ticker}: {exc}", file=sys.stderr)
        time.sleep(0.5)

    return markets




def scan_weather_series(
    session: Optional[requests.Session] = None,
    timeout: int = 10,
    extra_series: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Best-effort discovery helper for stored/weather dashboard workflows.

    Uses the existing exact-series market fetch path for known weather series and any
    explicitly supplied extra series tickers. This stays truthful to the currently
    supported API usage instead of assuming wildcard support.
    """
    series = list(WEATHER_SERIES)
    for s in (extra_series or []):
        if s and s not in series:
            series.append(s)

    s = session or requests.Session()
    discovered: list[dict[str, Any]] = []
    for series_ticker in series:
        city = SERIES_CITY.get(series_ticker, series_ticker)
        try:
            raw_markets = _fetch_markets_for_series(s, series_ticker, timeout)
            for m in raw_markets:
                if m.get("status") != "open":
                    continue
                title = (m.get("title") or m.get("subtitle") or "").lower()
                if not any(term in title for term in ("temp", "temperature", "degrees", "rain", "snow")):
                    continue
                parsed = _parse_market(m, city)
                if parsed:
                    parsed["discovery_series"] = series_ticker
                    discovered.append(parsed)
        except Exception as exc:
            print(f"[kalshi] discovery error fetching {series_ticker}: {exc}", file=sys.stderr)
    return discovered
def fetch_orderbook(
    ticker: str,
    session: Optional[requests.Session] = None,
    timeout: int = 10,
) -> dict[str, list[dict[str, Any]]]:
    """
    Fetch the orderbook for a ticker.

    Returns {"yes": [...], "no": [...]} where each list contains
    {"price": float, "size_usd": float} dicts sorted by price ascending.

    YES levels = YES bids (buyers). NO levels = NO bids (buyers).
    To buy YES, use NO bid ladder (implied ask = 1 - no_bid_price).
    To buy NO, use YES bid ladder (implied ask = 1 - yes_bid_price).
    """
    s = session or requests.Session()
    url = f"{KALSHI_BASE}/markets/{ticker}/orderbook"
    try:
        path = f"/trade-api/v2/markets/{ticker}/orderbook"
        headers = _kalshi_auth_headers("GET", path) or {}
        resp = s.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        raw = resp.json()
        data = raw.get("orderbook", {})
        data_fp = raw.get("orderbook_fp", {})
    except Exception as exc:
        print(f"[kalshi] orderbook error for {ticker}: {exc}", file=sys.stderr)
        return {"yes": [], "no": []}

    def _parse_fp(fp_levels: list) -> list[dict[str, Any]]:
        levels = []
        for price_dollars, count_fp in (fp_levels or []):
            price = float(price_dollars)
            levels.append({"price": price, "size_usd": price * float(count_fp)})
        return sorted(levels, key=lambda x: x["price"])

    def _parse_cents(cent_levels: list) -> list[dict[str, Any]]:
        levels = []
        for price_cents, size in (cent_levels or []):
            price = price_cents / 100.0
            levels.append({"price": price, "size_usd": price * size})
        return sorted(levels, key=lambda x: x["price"])

    # Prefer new fixed-point format (orderbook_fp) over legacy cents
    if data_fp and (data_fp.get("yes_dollars") or data_fp.get("no_dollars")):
        return {
            "yes": _parse_fp(data_fp.get("yes_dollars", [])),
            "no": _parse_fp(data_fp.get("no_dollars", [])),
        }
    return {
        "yes": _parse_cents(data.get("yes", [])),
        "no": _parse_cents(data.get("no", [])),
    }


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _fetch_markets_for_series(
    session: requests.Session,
    series_ticker: str,
    timeout: int,
) -> list[dict]:
    """
    Fetch all open markets for a series directly from /markets.

    Per Kalshi official docs (March 2026):
      GET /trade-api/v2/markets?series_ticker=KXHIGHNY&status=open

    Handles cursor-based pagination for series with many markets.
    """
    url = f"{KALSHI_BASE}/markets"
    all_markets: list[dict] = []
    cursor: str | None = None

    while True:
        params: dict[str, Any] = {
            "series_ticker": series_ticker,
            "status": "open",
            "limit": 200,
        }
        if cursor:
            params["cursor"] = cursor

        # Build auth headers for this specific request
        path = "/trade-api/v2/markets"
        headers = _kalshi_auth_headers("GET", path) or {}
        resp = session.get(url, params=params, headers=headers, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()

        batch = data.get("markets", [])
        all_markets.extend(batch)

        # Cursor pagination — empty cursor means no more pages
        cursor = data.get("cursor")
        if not cursor or not batch:
            break

    return all_markets


def _parse_market(m: dict, city: str) -> Optional[dict[str, Any]]:
    """Parse a raw Kalshi market dict into the bot's normalised format."""
    ticker = m.get("ticker", "")
    subtitle = m.get("subtitle") or m.get("title") or ""

    # Parse target date and threshold from ticker
    target_date, market_type, high_f, low_f = _parse_ticker(ticker, subtitle)
    if not target_date:
        return None

    # Determine temperature metric from series prefix (KXHIGH* → "high", KXLOW* → "low")
    _ticker_match = _TICKER_RE.search(ticker)
    _series = _ticker_match.group("series") if _ticker_match else ""
    temp_metric = SERIES_TEMP_METRIC.get(_series, "high")

    # Market price: support both legacy cents (yes_bid/yes_ask) and
    # new fixed-point dollar strings (yes_bid_dollars/yes_ask_dollars).
    # Kalshi deprecated integer cents fields as of March 2026.
    def _read_price(m: dict, field_cents: str, field_dollars: str) -> float:
        """Read price as 0-1 probability, preferring _dollars fields."""
        dollars_val = m.get(field_dollars)
        if dollars_val is not None:
            try:
                return float(dollars_val)
            except (ValueError, TypeError):
                pass
        cents_val = m.get(field_cents)
        if cents_val is not None and cents_val != 0:
            try:
                return int(cents_val) / 100.0
            except (ValueError, TypeError):
                pass
        return 0.0

    yes_bid = _read_price(m, "yes_bid", "yes_bid_dollars")
    yes_ask = _read_price(m, "yes_ask", "yes_ask_dollars")
    if yes_ask > 0:
        market_price = yes_ask
    elif yes_bid > 0:
        market_price = yes_bid
    else:
        market_price = 0.5

    market_price = max(0.01, min(0.99, market_price))

    return {
        "id": ticker,
        "ticker": ticker,
        "city": city,
        "target_date": target_date,
        "market_type": market_type,
        "high_f": high_f,
        "low_f": low_f,
        "market_price": market_price,
        "exchange": "kalshi",
        "volume": m.get("volume", 0),
        "open_interest": m.get("open_interest", 0),
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "temp_metric": temp_metric,
    }


def _parse_ticker(
    ticker: str,
    subtitle: str,
) -> tuple[Optional[str], str, Optional[float], Optional[float]]:
    """
    Parse ticker and subtitle into (target_date, market_type, high_f, low_f).

    Ticker formats:
        KXHIGHNY-26MAR13-T68       → above/below, threshold=68
        KXHIGHNY-26MAR13-B65T66    → band, low=65, high=66
    """
    m = _TICKER_RE.search(ticker)
    if not m:
        return None, "above", None, None

    # Parse date: 26MAR13 → 2026-03-13
    date_str = m.group("date")
    target_date = _parse_kalshi_date(date_str)
    if not target_date:
        return None, "above", None, None

    # Band market
    if m.group("low") is not None:
        low_f = float(m.group("low"))
        high_f = float(m.group("high"))
        return target_date, "band", high_f, low_f

    # Above/below — determine from subtitle
    threshold = float(m.group("threshold"))
    if _BELOW_RE.search(subtitle):
        return target_date, "below", threshold, None

    # Default to "above" (most common for high-temp markets)
    return target_date, "above", threshold, None


def _parse_kalshi_date(date_str: str) -> Optional[str]:
    """
    Convert Kalshi date format to ISO date string.
    '26MAR13' → '2026-03-13'
    """
    try:
        year_short = int(date_str[:2])
        month_str = date_str[2:5].upper()
        day = int(date_str[5:])
        month = _MONTH_MAP.get(month_str)
        if not month:
            return None
        year = 2000 + year_short
        return f"{year:04d}-{month:02d}-{day:02d}"
    except (ValueError, IndexError):
        return None
