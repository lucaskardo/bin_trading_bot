"""
Backfill real exchange data from Kalshi, Polymarket, Open-Meteo archive, and IEM ASOS climate history.

Usage:
    python3 scripts/backfill.py                      # download everything
    python3 scripts/backfill.py --kalshi-only         # just Kalshi
    python3 scripts/backfill.py --polymarket-only     # just Polymarket
    python3 scripts/backfill.py --forecasts-only      # just Open-Meteo (for dates already in DB)
    python3 scripts/backfill.py --climate             # download 10 years of IEM ASOS climate history
    python3 scripts/backfill.py --all                 # everything: Kalshi + Polymarket + forecasts + climate
    python3 scripts/backfill.py --skip-candles        # skip candlestick data (faster)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import io
import json
import math
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests

# ── path setup ────────────────────────────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).parent.parent))
from clients.kalshi_client import (
    SERIES_CITY,
    WEATHER_SERIES,
    _TICKER_RE,
    _parse_kalshi_date,
    _parse_ticker,
)
from clients.polymarket_client import (
    WEATHER_TAGS,
    _extract_city,
    _extract_date,
    _extract_threshold,
)
from clients.weather import CITY_COORDS

# ── constants ─────────────────────────────────────────────────────────────────
KALSHI_BASE  = "https://trading-api.kalshi.com/trade-api/v2"
GAMMA_BASE   = "https://gamma-api.polymarket.com"
CLOB_BASE    = "https://clob.polymarket.com"
PREV_RUNS_BASE = "https://previous-runs-api.open-meteo.com/v1/forecast"
IEM_DAILY    = "https://mesonet.agron.iastate.edu/cgi-bin/request/daily.py"
OPENMETEO_ARCHIVE_BASE = "https://archive-api.open-meteo.com/v1/archive"
NWS_POINTS_BASE = "https://api.weather.gov/points"
_NWS_HEADERS = {"User-Agent": "weather-trading-bot/1.0 (contact@example.com)"}

_TIMEOUT       = 30
_BATCH_DAYS    = 30
_SLEEP_KALSHI  = 1.0
_SLEEP_OTHER   = 0.5

# Parse "59" or "59°F" or "59 degrees" → 59.0
_TEMP_RE = re.compile(r"(\d+(?:\.\d+)?)")

# IEM ASOS station → (city, network)
STATION_CITY: dict[str, str] = {
    "KLGA": "NYC", "KORD": "CHI", "KLAX": "LA", "KDCA": "DC",
    "KSFO": "SF",  "KIAH": "HOU", "KMIA": "MIA", "KBOS": "BOS",
    "KDEN": "DEN", "KAUS": "AUS", "KPHL": "PHI", "KPHX": "PHX",
}
STATION_NETWORK: dict[str, str] = {
    "KLGA": "NY_ASOS", "KORD": "IL_ASOS", "KLAX": "CA_ASOS", "KDCA": "VA_ASOS",
    "KSFO": "CA_ASOS", "KIAH": "TX_ASOS", "KMIA": "FL_ASOS", "KBOS": "MA_ASOS",
    "KDEN": "CO_ASOS", "KAUS": "TX_ASOS", "KPHL": "PA_ASOS", "KPHX": "AZ_ASOS",
}
_CLIMATE_START_YEAR = 2015


# ── DB ────────────────────────────────────────────────────────────────────────

def _get_conn() -> sqlite3.Connection:
    db_path = Path(__file__).parent.parent / "data" / "bot.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _create_climate_tables(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS climate_history (
            station     TEXT NOT NULL,
            city        TEXT NOT NULL,
            date        TEXT NOT NULL,
            max_temp_f  REAL NOT NULL,
            PRIMARY KEY (station, date)
        );

        CREATE TABLE IF NOT EXISTS climate_stats (
            city        TEXT NOT NULL,
            month       INTEGER NOT NULL,
            mean_high_f REAL NOT NULL,
            std_high_f  REAL NOT NULL,
            p10_high_f  REAL NOT NULL,
            p90_high_f  REAL NOT NULL,
            n_years     INTEGER NOT NULL,
            PRIMARY KEY (city, month)
        );

        CREATE TABLE IF NOT EXISTS forecast_error_stats (
            city         TEXT NOT NULL,
            month        INTEGER NOT NULL,
            model        TEXT NOT NULL,
            lead_bucket  TEXT NOT NULL DEFAULT 'all',
            mean_error_f REAL,
            std_error_f  REAL,
            n            INTEGER NOT NULL,
            PRIMARY KEY (city, month, model, lead_bucket)
        );
    """)
    conn.commit()


def _create_tables(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS kalshi_markets (
            ticker          TEXT PRIMARY KEY,
            series_ticker   TEXT NOT NULL,
            city            TEXT NOT NULL,
            target_date     TEXT NOT NULL,
            market_type     TEXT NOT NULL,
            threshold_f     REAL,
            low_f           REAL,
            result          TEXT,
            actual_high_f   REAL,
            volume          REAL,
            open_interest   REAL,
            last_price      REAL,
            close_time      TEXT
        );

        CREATE TABLE IF NOT EXISTS kalshi_candles (
            ticker          TEXT NOT NULL,
            timestamp       TEXT NOT NULL,
            yes_bid         REAL,
            yes_ask         REAL,
            price_close     REAL,
            price_mean      REAL,
            volume          REAL,
            open_interest   REAL,
            PRIMARY KEY (ticker, timestamp)
        );

        CREATE TABLE IF NOT EXISTS polymarket_markets (
            condition_id        TEXT PRIMARY KEY,
            city                TEXT NOT NULL,
            target_date         TEXT NOT NULL,
            market_type         TEXT NOT NULL,
            threshold_f         REAL,
            low_f               REAL,
            result              TEXT,
            result_source       TEXT,
            volume              REAL,
            liquidity           REAL,
            end_date            TEXT,
            yes_price_final     REAL,
            yes_price_trading   REAL,
            actual_high_f       REAL,
            yes_token_id        TEXT,
            enable_order_book   INTEGER,
            fetched_at          TEXT
        );

        CREATE TABLE IF NOT EXISTS polymarket_candles (
            condition_id    TEXT NOT NULL,
            timestamp       TEXT NOT NULL,
            price           REAL,
            volume          REAL,
            PRIMARY KEY (condition_id, timestamp)
        );

        CREATE TABLE IF NOT EXISTS forecasts (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            market_id         TEXT,
            city              TEXT NOT NULL,
            target_date       TEXT NOT NULL,
            model_name        TEXT NOT NULL,
            predicted_high_f  REAL NOT NULL,
            predicted_low_f   REAL,
            confidence        REAL,
            ensemble_members_json TEXT,
            run_id            TEXT,
            publish_time      TEXT,
            source_url        TEXT,
            fetched_at        TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS settlement_cache (
            city              TEXT NOT NULL,
            target_date       TEXT NOT NULL,
            actual_high_f     REAL NOT NULL,
            station           TEXT NOT NULL,
            source_url        TEXT,
            fetched_at        TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (city, target_date)
        );

        CREATE TABLE IF NOT EXISTS experiments (
            id              TEXT PRIMARY KEY,
            description     TEXT,
            params_json     TEXT NOT NULL,
            baseline_brier  REAL,
            candidate_brier REAL,
            improvement_pct REAL,
            trade_count     INTEGER,
            status          TEXT NOT NULL DEFAULT 'pending',
            created_at      TEXT NOT NULL DEFAULT (datetime('now')),
            completed_at    TEXT
        );
    """)
    conn.commit()

    # Migrate existing polymarket_markets tables that are missing new columns
    _pm_new_cols = [
        ("result_source",     "TEXT"),
        ("yes_price_trading", "REAL"),
        ("actual_high_f",     "REAL"),
        ("yes_token_id",      "TEXT"),
        ("enable_order_book", "INTEGER"),
        ("fetched_at",        "TEXT"),
    ]
    for col_name, col_type in _pm_new_cols:
        try:
            conn.execute(
                f"ALTER TABLE polymarket_markets ADD COLUMN {col_name} {col_type}"
            )
            conn.commit()
        except Exception:
            pass  # column already exists


# ── helpers ───────────────────────────────────────────────────────────────────

def _parse_expiration_value(val: Optional[str]) -> Optional[float]:
    """Parse '59', '59°F', '59 degrees' → 59.0"""
    if not val:
        return None
    m = _TEMP_RE.search(str(val))
    return float(m.group(1)) if m else None


def _parse_json_list(field: Any) -> list:
    """Parse a field that may be a JSON string, list, empty string, or None."""
    if field is None:
        return []
    if isinstance(field, list):
        return field
    if isinstance(field, str):
        if not field.strip():
            return []
        try:
            val = json.loads(field)
            return val if isinstance(val, list) else []
        except (json.JSONDecodeError, ValueError):
            return []
    return []


def _batch_ranges(
    start: date, end: date, batch: int = _BATCH_DAYS
) -> list[tuple[date, date]]:
    ranges = []
    cur = start
    while cur <= end:
        batch_end = min(cur + timedelta(days=batch - 1), end)
        ranges.append((cur, batch_end))
        cur = batch_end + timedelta(days=1)
    return ranges


# ── Kalshi ────────────────────────────────────────────────────────────────────

def _fetch_settled_kalshi_markets(
    session: requests.Session,
    series_ticker: str,
) -> list[dict]:
    """Fetch all settled markets for a series (with pagination)."""
    all_markets: list[dict] = []

    for endpoint in (
        f"{KALSHI_BASE}/markets",
        f"{KALSHI_BASE}/historical/markets",
    ):
        cursor: Optional[str] = None
        while True:
            params: dict[str, Any] = {
                "series_ticker": series_ticker,
                "status": "settled",
                "limit": 200,
            }
            if cursor:
                params["cursor"] = cursor
            try:
                resp = session.get(endpoint, params=params, timeout=_TIMEOUT)
                if resp.status_code == 404:
                    break
                resp.raise_for_status()
                data = resp.json()
            except Exception as exc:
                print(f"    [warn] {endpoint}: {exc}")
                break

            batch = data.get("markets", [])
            all_markets.extend(batch)
            cursor = data.get("cursor")
            if not cursor or not batch:
                break
            time.sleep(_SLEEP_KALSHI)

    # Deduplicate by ticker
    seen: set[str] = set()
    unique: list[dict] = []
    for m in all_markets:
        t = m.get("ticker", "")
        if t and t not in seen:
            seen.add(t)
            unique.append(m)
    return unique


def _fetch_kalshi_candles(
    session: requests.Session,
    series_ticker: str,
    ticker: str,
) -> list[dict]:
    """Fetch hourly candlesticks for a settled market."""
    candles: list[dict] = []
    for endpoint in (
        f"{KALSHI_BASE}/series/{series_ticker}/markets/{ticker}/candlesticks",
        f"{KALSHI_BASE}/historical/markets/{ticker}/candlesticks",
    ):
        try:
            resp = session.get(
                endpoint,
                params={"period_interval": 60},
                timeout=_TIMEOUT,
            )
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            data = resp.json()
            candles = data.get("candlesticks", data.get("candles", []))
            if candles:
                break
        except Exception as exc:
            print(f"    [candle warn] {ticker}: {exc}")
    return candles


def _store_kalshi_markets(
    conn: sqlite3.Connection,
    series_ticker: str,
    city: str,
    raw_markets: list[dict],
) -> int:
    stored = 0
    for m in raw_markets:
        ticker = m.get("ticker", "")
        if not ticker:
            continue
        subtitle = m.get("subtitle") or m.get("title") or ""
        target_date, market_type, high_f, low_f = _parse_ticker(ticker, subtitle)
        if not target_date:
            continue

        threshold_f = high_f  # for above/below markets
        actual_high_f = _parse_expiration_value(m.get("expiration_value"))
        result = m.get("result")
        last_price = m.get("last_price_dollars") or (
            (m.get("last_price") or 0) / 100.0 if m.get("last_price") else None
        )
        close_time = m.get("close_time") or m.get("expiration_time")

        try:
            conn.execute(
                """INSERT OR IGNORE INTO kalshi_markets
                   (ticker, series_ticker, city, target_date, market_type,
                    threshold_f, low_f, result, actual_high_f, volume,
                    open_interest, last_price, close_time)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ticker, series_ticker, city, target_date, market_type,
                    threshold_f, low_f, result, actual_high_f,
                    m.get("volume_fp") or m.get("volume"),
                    m.get("open_interest_fp") or m.get("open_interest"),
                    last_price, close_time,
                ),
            )
            stored += 1
        except Exception as exc:
            print(f"    [db warn] kalshi_markets {ticker}: {exc}")
    conn.commit()
    return stored


def _store_kalshi_candles(
    conn: sqlite3.Connection,
    ticker: str,
    candles: list[dict],
) -> int:
    stored = 0
    for c in candles:
        ts = c.get("end_period_ts") or c.get("ts") or c.get("time") or ""
        if isinstance(ts, (int, float)):
            ts = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        if not ts:
            continue

        # Price fields vary: open/high/low/close or yes_bid/yes_ask
        price_close = (
            c.get("close") or c.get("yes_price") or
            c.get("price_close") or c.get("yes_close")
        )
        price_mean = c.get("mean") or c.get("yes_mean")
        yes_bid = c.get("yes_bid") or c.get("bid")
        yes_ask = c.get("yes_ask") or c.get("ask")
        vol = c.get("volume") or c.get("volume_fp")
        oi = c.get("open_interest") or c.get("open_interest_fp")

        try:
            conn.execute(
                """INSERT OR IGNORE INTO kalshi_candles
                   (ticker, timestamp, yes_bid, yes_ask, price_close,
                    price_mean, volume, open_interest)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (ticker, ts, yes_bid, yes_ask, price_close, price_mean, vol, oi),
            )
            stored += 1
        except Exception as exc:
            print(f"    [db warn] kalshi_candles {ticker}: {exc}")
    conn.commit()
    return stored


def _populate_settlement_cache_from_kalshi(conn: sqlite3.Connection) -> int:
    """Copy city/date/actual_high_f from kalshi_markets into settlement_cache."""
    rows = conn.execute(
        """SELECT city, target_date, actual_high_f
           FROM kalshi_markets
           WHERE actual_high_f IS NOT NULL"""
    ).fetchall()

    stored = 0
    now = datetime.now(timezone.utc).isoformat()
    for row in rows:
        try:
            conn.execute(
                """INSERT OR IGNORE INTO settlement_cache
                   (city, target_date, actual_high_f, station, source_url, fetched_at)
                   VALUES (?,?,?,?,?,?)""",
                (row["city"], row["target_date"], row["actual_high_f"],
                 "KALSHI", "backfill:kalshi-expiration", now),
            )
            stored += 1
        except Exception:
            pass
    conn.commit()
    return stored


def backfill_kalshi(
    conn: sqlite3.Connection,
    skip_candles: bool = False,
) -> set[tuple[str, str]]:
    """Returns set of (city, date) tuples that have settled markets."""
    session = requests.Session()
    city_dates: set[tuple[str, str]] = set()

    for series_ticker in WEATHER_SERIES:
        city = SERIES_CITY.get(series_ticker, "")
        if not city:
            continue

        print(f"\n[backfill] Kalshi {series_ticker} ({city})...")
        try:
            raw = _fetch_settled_kalshi_markets(session, series_ticker)
        except Exception as exc:
            print(f"  [error] {exc}")
            continue
        time.sleep(_SLEEP_KALSHI)

        n_stored = _store_kalshi_markets(conn, series_ticker, city, raw)

        # Collect parseable markets for candle fetch
        parseable = []
        for m in raw:
            ticker = m.get("ticker", "")
            subtitle = m.get("subtitle") or m.get("title") or ""
            target_date, _, _, _ = _parse_ticker(ticker, subtitle)
            if target_date:
                city_dates.add((city, target_date))
                parseable.append(ticker)

        n_candles = 0
        if not skip_candles:
            for ticker in parseable:
                try:
                    candles = _fetch_kalshi_candles(session, series_ticker, ticker)
                    n_candles += _store_kalshi_candles(conn, ticker, candles)
                except Exception as exc:
                    print(f"  [candle error] {ticker}: {exc}")
                time.sleep(_SLEEP_KALSHI)

        print(f"  {len(raw)} settled markets found, {n_stored} stored, "
              f"{n_candles} candles")

    n_sc = _populate_settlement_cache_from_kalshi(conn)
    print(f"\n[backfill] Kalshi → populated {n_sc} settlement_cache rows")
    return city_dates


# ── Polymarket ─────────────────────────────────────────────────────────────────

def _fetch_weather_tag_ids(session: requests.Session) -> list[str]:
    """Discover numeric weather-related tag IDs from GET /tags."""
    try:
        resp = session.get(f"{GAMMA_BASE}/tags", timeout=_TIMEOUT)
        resp.raise_for_status()
        tags = resp.json()
        if not isinstance(tags, list):
            tags = tags.get("tags", [])
        weather_terms = {"weather", "temperature", "climate", "daily-temperature"}
        ids = []
        for tag in tags:
            slug = (tag.get("slug") or "").lower()
            label = (tag.get("label") or "").lower()
            if any(t in slug or t in label for t in weather_terms):
                tag_id = tag.get("id")
                if tag_id:
                    ids.append(str(tag_id))
        return ids
    except Exception as exc:
        print(f"  [polymarket warn] tag discovery: {exc}")
        return []


def _fetch_resolved_polymarket_events(session: requests.Session) -> list[dict]:
    url = f"{GAMMA_BASE}/events"
    seen_ids: set = set()
    all_events: list[dict] = []
    limit = 100

    # Discover weather tag IDs for secondary query
    tag_ids = _fetch_weather_tag_ids(session)

    # Primary: fetch by slug with offset pagination
    for tag in WEATHER_TAGS:
        for closed_param in ("true", None):
            offset = 0
            while True:
                params: dict[str, Any] = {"tag_slug": tag, "limit": limit, "offset": offset}
                if closed_param:
                    params["closed"] = closed_param
                else:
                    params["active"] = "false"
                try:
                    resp = session.get(url, params=params, timeout=_TIMEOUT)
                    resp.raise_for_status()
                    data = resp.json()
                    events = data if isinstance(data, list) else data.get("events", [])
                    for event in events:
                        eid = event.get("id") or event.get("slug")
                        if eid:
                            if eid not in seen_ids:
                                seen_ids.add(eid)
                                all_events.append(event)
                        else:
                            all_events.append(event)
                    if len(events) < limit:
                        break
                    offset += limit
                except Exception as exc:
                    print(f"  [polymarket warn] tag={tag} closed={closed_param}: {exc}")
                    break
                time.sleep(_SLEEP_OTHER)

    # Secondary: fetch by numeric tag_id (catches markets not indexed by slug)
    for tag_id in tag_ids:
        for closed_param in ("true", None):
            offset = 0
            while True:
                params = {"tag_id": tag_id, "limit": limit, "offset": offset}
                if closed_param:
                    params["closed"] = closed_param
                else:
                    params["active"] = "false"
                try:
                    resp = session.get(url, params=params, timeout=_TIMEOUT)
                    resp.raise_for_status()
                    data = resp.json()
                    events = data if isinstance(data, list) else data.get("events", [])
                    for event in events:
                        eid = event.get("id") or event.get("slug")
                        if eid:
                            if eid not in seen_ids:
                                seen_ids.add(eid)
                                all_events.append(event)
                        else:
                            all_events.append(event)
                    if len(events) < limit:
                        break
                    offset += limit
                except Exception as exc:
                    print(f"  [polymarket warn] tag_id={tag_id}: {exc}")
                    break
                time.sleep(_SLEEP_OTHER)

    return all_events


def _fetch_polymarket_price_history(
    session: requests.Session,
    condition_id: str,
) -> list[dict]:
    """Fetch hourly price history from CLOB (condition_id), fall back to Gamma."""
    try:
        resp = session.get(
            f"{CLOB_BASE}/prices-history",
            params={"market": condition_id, "fidelity": 60},
            timeout=_TIMEOUT,
        )
        if resp.ok:
            data = resp.json()
            history = data.get("history", data if isinstance(data, list) else [])
            if history:
                return history
    except Exception:
        pass

    try:
        resp = session.get(
            f"{GAMMA_BASE}/markets/{condition_id}/prices",
            timeout=_TIMEOUT,
        )
        if resp.ok:
            data = resp.json()
            return data if isinstance(data, list) else data.get("prices", [])
    except Exception:
        pass

    return []


def _fetch_polymarket_trading_price(
    session: requests.Session,
    yes_token_id: str,
    end_ts: int,
) -> Optional[float]:
    """
    Fetch pre-settlement trading price from CLOB using the YES token ID.
    Window: [end_ts - 72h, end_ts - 12h] to avoid settlement artifacts.
    Progressive fidelity fallback: 60 → 240 → 720 → 1440 minutes.
    Returns median of non-extreme prices, or None.
    """
    start_ts = end_ts - 72 * 3600
    window_end_ts = end_ts - 12 * 3600

    for fidelity in (60, 240, 720, 1440):
        try:
            resp = session.get(
                f"{CLOB_BASE}/prices-history",
                params={
                    "market": yes_token_id,
                    "startTs": start_ts,
                    "endTs": window_end_ts,
                    "fidelity": fidelity,
                },
                timeout=_TIMEOUT,
            )
            if not resp.ok:
                continue
            data = resp.json()
            history = data.get("history", data if isinstance(data, list) else [])
            if not history:
                continue

            prices = []
            for h in history:
                p = h.get("p") or h.get("price") or h.get("close")
                if p is not None:
                    try:
                        pf = float(p)
                        if 0.02 < pf < 0.98:  # filter settlement artifacts
                            prices.append(pf)
                    except (ValueError, TypeError):
                        pass

            if prices:
                prices.sort()
                mid = len(prices) // 2
                if len(prices) % 2 == 1:
                    return prices[mid]
                return (prices[mid - 1] + prices[mid]) / 2
        except Exception:
            continue

    return None


def _hydrate_polymarket_token_ids(
    conn: sqlite3.Connection,
    session: requests.Session,
) -> int:
    """For markets missing yes_token_id, fetch GET /markets/{condition_id} individually."""
    rows = conn.execute(
        "SELECT condition_id FROM polymarket_markets WHERE yes_token_id IS NULL"
    ).fetchall()

    updated = 0
    now = datetime.now(timezone.utc).isoformat()

    for row in rows:
        cid = row["condition_id"]
        try:
            resp = session.get(f"{GAMMA_BASE}/markets/{cid}", timeout=_TIMEOUT)
            if not resp.ok:
                continue
            market = resp.json()
            clob_token_ids = _parse_json_list(market.get("clobTokenIds"))
            yes_token_id = clob_token_ids[0] if clob_token_ids else None
            enable_order_book = 1 if market.get("enableOrderBook") else 0
            volume = float(market.get("volumeNum") or market.get("volume") or 0)
            liquidity = float(market.get("liquidityNum") or market.get("liquidity") or 0)

            if yes_token_id:
                conn.execute(
                    """UPDATE polymarket_markets
                       SET yes_token_id=?, enable_order_book=?, volume=?,
                           liquidity=?, fetched_at=?
                       WHERE condition_id=?""",
                    (yes_token_id, enable_order_book, volume, liquidity, now, cid),
                )
                updated += 1
        except Exception as exc:
            print(f"  [hydrate warn] {cid}: {exc}")
        time.sleep(0.5)

    conn.commit()
    return updated


def _crossref_polymarket_actuals(conn: sqlite3.Connection) -> int:
    """Fill actual_high_f on polymarket_markets from settlement_cache and climate_history."""
    # First: match from settlement_cache (most authoritative — official station data)
    conn.execute("""
        UPDATE polymarket_markets
        SET actual_high_f = (
            SELECT s.actual_high_f
            FROM settlement_cache s
            WHERE s.city = polymarket_markets.city
              AND s.target_date = polymarket_markets.target_date
            LIMIT 1
        )
        WHERE actual_high_f IS NULL
    """)

    # Second: match from climate_history (IEM ASOS daily max)
    conn.execute("""
        UPDATE polymarket_markets
        SET actual_high_f = (
            SELECT ch.max_temp_f
            FROM climate_history ch
            WHERE ch.city = polymarket_markets.city
              AND ch.date = polymarket_markets.target_date
            LIMIT 1
        )
        WHERE actual_high_f IS NULL
    """)

    conn.commit()
    n = conn.execute(
        "SELECT COUNT(*) FROM polymarket_markets WHERE actual_high_f IS NOT NULL"
    ).fetchone()[0]
    return n


def _store_polymarket_markets(
    conn: sqlite3.Connection,
    events: list[dict],
) -> tuple[int, list[str]]:
    """Returns (count upserted, list of condition_ids)."""
    stored = 0
    condition_ids: list[str] = []
    now = datetime.now(timezone.utc).isoformat()

    for event in events:
        is_closed = event.get("closed") or False
        for market in event.get("markets", []):
            question = market.get("question") or event.get("title") or ""
            description = market.get("description") or ""
            full_text = f"{question} {description}"

            city = _extract_city(full_text)
            if not city:
                continue

            target_date = None
            end_date_str = market.get("endDate") or event.get("endDate") or ""
            if end_date_str:
                target_date = end_date_str[:10]
            if not target_date:
                target_date = _extract_date(full_text)
            if not target_date:
                continue

            market_type, high_f, low_f = _extract_threshold(full_text)
            if high_f is None and low_f is None:
                continue

            condition_id = market.get("conditionId") or market.get("id") or ""
            if not condition_id:
                continue

            outcome_prices = _parse_json_list(market.get("outcomePrices"))
            clob_token_ids = _parse_json_list(market.get("clobTokenIds"))

            yes_token_id = clob_token_ids[0] if clob_token_ids else None
            enable_order_book = 1 if market.get("enableOrderBook") else 0

            try:
                yes_price_final = float(outcome_prices[0]) if outcome_prices else None
            except (IndexError, ValueError, TypeError):
                yes_price_final = None

            # Derive result from outcomePrices when market is closed
            result = None
            result_source = None
            raw_resolution = market.get("resolution") or market.get("outcome") or ""
            if raw_resolution and str(raw_resolution).strip():
                result = str(raw_resolution).strip().lower()
                result_source = "api_resolution"
            elif (is_closed or market.get("closed")) and outcome_prices:
                try:
                    yes_val = float(outcome_prices[0])
                    no_val = (
                        float(outcome_prices[1])
                        if len(outcome_prices) > 1
                        else (1 - yes_val)
                    )
                    if yes_val >= 0.99:
                        result = "yes"
                        result_source = "derived_outcomePrices"
                    elif no_val >= 0.99 or yes_val <= 0.01:
                        result = "no"
                        result_source = "derived_outcomePrices"
                except (ValueError, TypeError, IndexError):
                    pass

            volume = float(market.get("volume") or 0)
            liquidity = float(market.get("liquidity") or 0)

            try:
                conn.execute(
                    """INSERT INTO polymarket_markets
                       (condition_id, city, target_date, market_type, threshold_f,
                        low_f, result, result_source, volume, liquidity, end_date,
                        yes_price_final, yes_token_id, enable_order_book, fetched_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(condition_id) DO UPDATE SET
                         result=COALESCE(excluded.result, result),
                         result_source=COALESCE(excluded.result_source, result_source),
                         yes_price_final=excluded.yes_price_final,
                         yes_token_id=COALESCE(excluded.yes_token_id, yes_token_id),
                         enable_order_book=excluded.enable_order_book,
                         volume=excluded.volume,
                         liquidity=excluded.liquidity,
                         fetched_at=excluded.fetched_at""",
                    (
                        condition_id, city, target_date, market_type,
                        high_f, low_f, result, result_source, volume, liquidity,
                        end_date_str or None, yes_price_final, yes_token_id,
                        enable_order_book, now,
                    ),
                )
                stored += 1
                condition_ids.append(condition_id)
            except Exception as exc:
                print(f"  [db warn] polymarket_markets {condition_id}: {exc}")

    conn.commit()
    return stored, condition_ids


def _store_polymarket_candles(
    conn: sqlite3.Connection,
    condition_id: str,
    history: list[dict],
) -> int:
    stored = 0
    for h in history:
        ts = h.get("t") or h.get("timestamp") or h.get("time") or ""
        if isinstance(ts, (int, float)):
            ts = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        if not ts:
            continue
        price = h.get("p") or h.get("price") or h.get("close")
        volume = h.get("v") or h.get("volume")
        try:
            conn.execute(
                """INSERT OR IGNORE INTO polymarket_candles
                   (condition_id, timestamp, price, volume)
                   VALUES (?,?,?,?)""",
                (condition_id, str(ts), price, volume),
            )
            stored += 1
        except Exception:
            pass
    conn.commit()
    return stored


def backfill_polymarket(
    conn: sqlite3.Connection,
    skip_candles: bool = False,
) -> set[tuple[str, str]]:
    """Returns set of (city, date) tuples from resolved markets."""
    session = requests.Session()
    city_dates: set[tuple[str, str]] = set()

    print("\n[backfill] Polymarket: fetching resolved weather events...")
    events = _fetch_resolved_polymarket_events(session)
    print(f"  {len(events)} events fetched")

    n_stored, condition_ids = _store_polymarket_markets(conn, events)
    print(f"  {n_stored} markets upserted")

    # Hydration pass: fill missing yes_token_id via individual market fetches
    n_hydrated = _hydrate_polymarket_token_ids(conn, session)
    print(f"  {n_hydrated} markets hydrated with token IDs")

    # Collect city/dates for forecast backfill
    rows = conn.execute(
        "SELECT city, target_date FROM polymarket_markets"
    ).fetchall()
    for row in rows:
        city_dates.add((row["city"], row["target_date"]))

    # Always fetch windowed pre-settlement trading prices via CLOB token IDs.
    # This is O(1) API call per market — much lighter than full candle history.
    # Only fetch for resolved markets with past end_dates.
    rows_with_token = conn.execute(
        """SELECT condition_id, yes_token_id, end_date
           FROM polymarket_markets
           WHERE yes_token_id IS NOT NULL
             AND result IS NOT NULL
             AND yes_price_trading IS NULL
             AND end_date IS NOT NULL"""
    ).fetchall()
    n_prices = 0
    if rows_with_token:
        print(f"  Fetching trading prices for {len(rows_with_token)} resolved markets (parallel)...")

        def _fetch_one(row: sqlite3.Row) -> tuple[str, Optional[float]]:
            cid = row["condition_id"]
            token_id = row["yes_token_id"]
            end_date_str = row["end_date"]
            try:
                try:
                    end_dt = datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
                except ValueError:
                    end_dt = datetime.fromisoformat(end_date_str[:10] + "T00:00:00+00:00")
                end_ts = int(end_dt.timestamp())
                price = _fetch_polymarket_trading_price(session, token_id, end_ts)
                return cid, price
            except Exception as exc:
                print(f"  [price warn] {cid}: {exc}")
                return cid, None

        results: list[tuple[str, Optional[float]]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            futures = {}
            for row in rows_with_token:
                futures[executor.submit(_fetch_one, row)] = row["condition_id"]
                time.sleep(0.05)

            total = len(futures)
            for i, future in enumerate(concurrent.futures.as_completed(futures), 1):
                cid, price = future.result()
                results.append((cid, price))
                if i % 50 == 0:
                    print(f"    {i}/{total} prices fetched")

        for cid, price in results:
            if price is not None:
                conn.execute(
                    "UPDATE polymarket_markets SET yes_price_trading=? WHERE condition_id=?",
                    (price, cid),
                )
                n_prices += 1
        conn.commit()
    print(f"  {n_prices} trading prices fetched")

    # Fetch raw candle history for polymarket_candles table (only without --skip-candles)
    if not skip_candles:
        n_candles = 0
        for cid in condition_ids:
            try:
                history = _fetch_polymarket_price_history(session, cid)
                n_candles += _store_polymarket_candles(conn, cid, history)
            except Exception as exc:
                print(f"  [candle error] {cid}: {exc}")
            time.sleep(_SLEEP_OTHER)
        print(f"  {n_candles} raw candle points stored")

    # Cross-reference actual temperatures from settlement_cache / climate_history
    n_actuals = _crossref_polymarket_actuals(conn)
    print(f"  {n_actuals} markets now have actual_high_f")

    return city_dates


# ── Open-Meteo previous-runs forecasts ────────────────────────────────────────
# We use previous-runs-api to get the forecast that was actually available
# BEFORE the target date, avoiding lookahead bias.
# For each target date we fetch the model run from 1 day prior (past_days offset).

def _fetch_previous_run_forecast(
    lat: float, lon: float, target: date, model: str
) -> Optional[dict]:
    """
    Fetch the forecast issued ~3 days before target from the previous-runs API.
    Returns the parsed JSON or None on error.
    """
    # previous-runs API: use start_date/end_date anchored to the run date
    # The run date is target - 3 days; we request target as end_date so the
    # API returns the model's prediction for that date.
    run_date = target - timedelta(days=3)
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": run_date.isoformat(),
        "end_date": target.isoformat(),
        "models": model,
        "daily": "temperature_2m_max",
        "temperature_unit": "fahrenheit",
        "timezone": "UTC",
    }
    delay = 2.0
    for attempt in range(4):  # 1 initial + 3 retries
        try:
            resp = requests.get(PREV_RUNS_BASE, params=params, timeout=_TIMEOUT)
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt < 3:
                    time.sleep(delay)
                    delay *= 2
                    continue
            resp.raise_for_status()
            return resp.json()
        except requests.HTTPError:
            raise
        except requests.RequestException as exc:
            if attempt < 3:
                time.sleep(delay)
                delay *= 2
                continue
            raise
    return None


def _store_previous_run_forecasts(
    conn: sqlite3.Connection,
    city: str,
    target: date,
    model_name: str,
    data: dict,
) -> int:
    """Parse previous-runs response and insert forecast row for target date."""
    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    target_str = target.isoformat()
    stored = 0
    now = datetime.now(timezone.utc).isoformat()

    # Find the index for our target date
    if target_str not in dates:
        return 0
    idx = dates.index(target_str)

    # previous-runs API returns temperature_2m_max (single model requested)
    val = None
    for key in ("temperature_2m_max", f"temperature_2m_max_{data.get('model', '')}"):
        arr = daily.get(key)
        if isinstance(arr, list) and len(arr) > idx:
            val = arr[idx]
            break
    if val is None:
        return 0

    run_date = target - timedelta(days=3)
    run_id = run_date.strftime("%Y%m%d") + "00"
    publish_time = run_date.isoformat() + "T12:00:00+00:00"  # midday run of 3-days-prior

    try:
        conn.execute(
            """INSERT OR IGNORE INTO forecasts
               (city, target_date, model_name, predicted_high_f,
                run_id, publish_time, source_url, fetched_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (city, target_str, model_name, float(val),
             run_id, publish_time,
             "backfill:open-meteo-previous-runs", now),
        )
        stored += 1
    except Exception:
        pass
    conn.commit()
    return stored


_PREV_RUNS_MODEL_MAP = {
    "gfs_seamless": "GFS",
    "ecmwf_ifs025": "ECMWF",
    "icon_seamless": "ICON",
}


# ── NWS forecast (4th model, US cities only) ──────────────────────────────────

def _fetch_nws_forecast_periods(lat: float, lon: float) -> list[dict]:
    """Fetch NWS 7-day forecast periods for a lat/lon. Returns list of period dicts."""
    # Step 1: resolve grid point
    resp = requests.get(
        f"{NWS_POINTS_BASE}/{lat},{lon}",
        headers=_NWS_HEADERS,
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    forecast_url = resp.json()["properties"]["forecast"]

    # Step 2: fetch daily forecast
    resp2 = requests.get(forecast_url, headers=_NWS_HEADERS, timeout=_TIMEOUT)
    resp2.raise_for_status()
    return resp2.json()["properties"]["periods"]


def _backfill_nws_forecasts(
    conn: sqlite3.Connection,
    city_dates: set[tuple[str, str]],
) -> int:
    """Fetch NWS 7-day forecasts for US cities and store with model_name='NWS'.

    NWS only provides the next ~7 days, so only target dates within that window
    will be stored. International cities are skipped.
    """
    us_cities = set(STATION_CITY.values())
    today = date.today()
    max_future = today + timedelta(days=8)

    # Group dates by city, filtered to US + future window
    city_date_map: dict[str, list[date]] = {}
    for city, date_str in city_dates:
        if city not in us_cities or city not in CITY_COORDS:
            continue
        try:
            d = date.fromisoformat(date_str)
        except ValueError:
            continue
        if d < today or d > max_future:
            continue
        city_date_map.setdefault(city, []).append(d)

    if not city_date_map:
        return 0

    now = datetime.now(timezone.utc).isoformat()
    run_id = today.strftime("%Y%m%d") + "00"
    total = 0

    for city, target_dates in city_date_map.items():
        lat, lon = CITY_COORDS[city]
        try:
            periods = _fetch_nws_forecast_periods(lat, lon)
        except Exception as exc:
            print(f"  [nws error] {city}: {exc}")
            continue

        # Build date → daytime high temp from NWS periods
        date_temps: dict[str, float] = {}
        for period in periods:
            if not period.get("isDaytime"):
                continue
            start_date = (period.get("startTime") or "")[:10]
            temp = period.get("temperature")
            if start_date and temp is not None:
                date_temps[start_date] = float(temp)

        for target in target_dates:
            target_str = target.isoformat()
            if target_str not in date_temps:
                continue
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO forecasts
                       (city, target_date, model_name, predicted_high_f,
                        run_id, publish_time, source_url, fetched_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (city, target_str, "NWS", date_temps[target_str],
                     run_id, now, "backfill:nws-api", now),
                )
                total += 1
            except Exception as exc:
                print(f"  [db warn] NWS {city} {target_str}: {exc}")

        conn.commit()
        time.sleep(_SLEEP_OTHER)

    return total


def backfill_forecasts(
    conn: sqlite3.Connection,
    city_dates: set[tuple[str, str]],
) -> None:
    """Fetch Open-Meteo previous-runs forecasts for each city/date pair.

    Each forecast is the model output issued 3 days BEFORE the target date,
    eliminating lookahead bias. Uses a ThreadPoolExecutor for parallel fetching;
    all DB writes are done serially after all futures complete.
    """
    city_date_map: dict[str, list[date]] = {}
    for city, date_str in city_dates:
        if city not in CITY_COORDS:
            continue
        try:
            d = date.fromisoformat(date_str)
        except ValueError:
            continue
        city_date_map.setdefault(city, []).append(d)

    today = date.today()

    # Collect all (city, lat, lon, target, om_key, model_name) work items,
    # skipping any city/date/model triples already present in the DB.
    WorkItem = tuple  # (city, lat, lon, target, om_key, model_name)
    work_items: list[WorkItem] = []
    for city, dates in city_date_map.items():
        lat, lon = CITY_COORDS[city]
        # Need run_date (target - 3 days) to be in the past
        valid_dates = [d for d in dates if d <= today]
        if not valid_dates:
            continue
        for target in sorted(valid_dates):
            target_str = target.isoformat()
            existing_models = {
                row[0] for row in conn.execute(
                    """SELECT model_name FROM forecasts
                       WHERE city=? AND target_date=?
                         AND source_url='backfill:open-meteo-previous-runs'""",
                    (city, target_str),
                ).fetchall()
            }
            needed = set(_PREV_RUNS_MODEL_MAP.values()) - existing_models
            for om_key, model_name in _PREV_RUNS_MODEL_MAP.items():
                if model_name in needed:
                    work_items.append((city, lat, lon, target, om_key, model_name))

    total_items = len(work_items)
    print(f"\n[backfill] Forecasts: {total_items} fetch tasks across {len(city_date_map)} cities")
    if not total_items:
        return

    # Parallel fetch — collect raw API responses in memory; no DB writes in threads.
    FetchResult = tuple  # (city, target, model_name, data_or_None)
    fetch_results: list[FetchResult] = []

    def _fetch_one(item: WorkItem) -> FetchResult:
        city, lat, lon, target, om_key, model_name = item
        try:
            data = _fetch_previous_run_forecast(lat, lon, target, om_key)
            return (city, target, model_name, data)
        except Exception as exc:
            print(f"  [error] {city} {target.isoformat()} {model_name}: {exc}")
            return (city, target, model_name, None)

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        futures = []
        for item in work_items:
            futures.append(executor.submit(_fetch_one, item))
            time.sleep(0.02)  # gentle dispatch delay
        for fut in concurrent.futures.as_completed(futures):
            fetch_results.append(fut.result())

    # Serial batch-insert — sqlite3 is not thread-safe for writes.
    total = 0
    now = datetime.now(timezone.utc).isoformat()
    for city, target, model_name, data in fetch_results:
        if data is None:
            continue
        daily = data.get("daily") or {}
        dates_list = daily.get("time") or []
        target_str = target.isoformat()
        if target_str not in dates_list:
            continue
        idx = dates_list.index(target_str)
        val = None
        for key in ("temperature_2m_max", f"temperature_2m_max_{data.get('model', '')}"):
            arr = daily.get(key)
            if isinstance(arr, list) and len(arr) > idx:
                val = arr[idx]
                break
        if val is None:
            continue
        run_date = target - timedelta(days=3)
        run_id = run_date.strftime("%Y%m%d") + "00"
        publish_time = run_date.isoformat() + "T12:00:00+00:00"
        try:
            conn.execute(
                """INSERT OR IGNORE INTO forecasts
                   (city, target_date, model_name, predicted_high_f,
                    run_id, publish_time, source_url, fetched_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (city, target_str, model_name, float(val),
                 run_id, publish_time,
                 "backfill:open-meteo-previous-runs", now),
            )
            total += 1
        except Exception as exc:
            print(f"  [db warn] {city} {target_str} {model_name}: {exc}")

    conn.commit()
    print(f"[backfill] Stored {total} forecast rows from {len(fetch_results)} fetches")

    # NWS 7-day forecast for US cities (upcoming dates only)
    n_nws = _backfill_nws_forecasts(conn, city_dates)
    if n_nws:
        print(f"[backfill] NWS: stored {n_nws} forecast rows")


# ── IEM ASOS climate history ──────────────────────────────────────────────────

def _fetch_iem_daily(station: str, network: str, year_start: int) -> list[tuple[str, float]]:
    """
    Fetch daily max temperatures from IEM ASOS for a station.
    Returns list of (date_str, max_temp_f) tuples.
    """
    today = date.today()
    # IEM uses 3-letter station IDs (without the leading "K" ICAO prefix)
    iem_station = station.lstrip("K") if len(station) == 4 and station.startswith("K") else station
    params = {
        "network": network,
        "stations": iem_station,
        "year1": year_start, "month1": 1, "day1": 1,
        "year2": today.year, "month2": today.month, "day2": today.day,
        "var": "max_temp_f",
        "format": "comma",
        "what": "daily",
    }
    resp = requests.get(IEM_DAILY, params=params, timeout=60)
    resp.raise_for_status()
    text = resp.text

    rows: list[tuple[str, float]] = []
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        date_val = (row.get("day") or row.get("date") or "").strip()
        temp_val = (row.get("max_temp_f") or "").strip()
        if not date_val or not temp_val or temp_val in ("M", "T", "", "None"):
            continue
        try:
            rows.append((date_val[:10], float(temp_val)))
        except ValueError:
            pass
    return rows


def _compute_climate_stats(
    conn: sqlite3.Connection,
    city: str,
    station: str,
) -> int:
    """Compute per-month climate stats for a city from climate_history and upsert."""
    rows = conn.execute(
        "SELECT date, max_temp_f FROM climate_history WHERE station = ?",
        (station,),
    ).fetchall()
    if not rows:
        return 0

    # Group by month
    by_month: dict[int, list[float]] = {m: [] for m in range(1, 13)}
    years_by_month: dict[int, set[int]] = {m: set() for m in range(1, 13)}
    for r in rows:
        try:
            d = date.fromisoformat(r[0])
            by_month[d.month].append(float(r[1]))
            years_by_month[d.month].add(d.year)
        except (ValueError, TypeError):
            pass

    stored = 0
    for month, temps in by_month.items():
        if len(temps) < 10:
            continue
        temps_sorted = sorted(temps)
        n = len(temps_sorted)
        mean_v = sum(temps_sorted) / n
        variance = sum((t - mean_v) ** 2 for t in temps_sorted) / n
        std_v = math.sqrt(variance)
        p10_v = temps_sorted[max(0, int(0.10 * n))]
        p90_v = temps_sorted[min(n - 1, int(0.90 * n))]
        n_years = len(years_by_month[month])
        try:
            conn.execute(
                """INSERT OR REPLACE INTO climate_stats
                   (city, month, mean_high_f, std_high_f, p10_high_f, p90_high_f, n_years)
                   VALUES (?,?,?,?,?,?,?)""",
                (city, month, mean_v, std_v, p10_v, p90_v, n_years),
            )
            stored += 1
        except Exception as exc:
            print(f"  [db warn] climate_stats {city}/{month}: {exc}")
    conn.commit()
    return stored


def backfill_climate(conn: sqlite3.Connection) -> None:
    """Download 10+ years of IEM ASOS data and compute climate_stats."""
    _create_climate_tables(conn)
    session = requests.Session()
    total_rows = 0
    total_stats = 0

    for station, city in STATION_CITY.items():
        network = STATION_NETWORK[station]
        print(f"\n[climate] {station} ({city}, {network})...")
        try:
            rows = _fetch_iem_daily(station, network, _CLIMATE_START_YEAR)
        except Exception as exc:
            print(f"  [error] fetch failed: {exc}")
            continue

        stored = 0
        for date_str, temp_f in rows:
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO climate_history
                       (station, city, date, max_temp_f)
                       VALUES (?,?,?,?)""",
                    (station, city, date_str, temp_f),
                )
                stored += 1
            except Exception:
                pass
        conn.commit()
        total_rows += stored
        print(f"  {len(rows)} rows fetched, {stored} stored")

        n_stats = _compute_climate_stats(conn, city, station)
        total_stats += n_stats
        print(f"  {n_stats} monthly stats computed")
        time.sleep(_SLEEP_OTHER)

    print(f"\n[climate] Done: {total_rows} history rows, {total_stats} climate_stats rows")


def _backfill_openmeteo_actuals(
    conn: sqlite3.Connection,
    cities: Optional[list[str]] = None,
) -> int:
    """Fetch actual observed daily max temperatures from Open-Meteo Archive API
    for cities NOT covered by IEM ASOS (international cities and any US cities
    missing from STATION_CITY).

    Stores in climate_history with station=city_code, city=city_code.
    """
    _create_climate_tables(conn)
    asos_cities = set(STATION_CITY.values())

    if cities is None:
        cities = [c for c in CITY_COORDS if c not in asos_cities]

    if not cities:
        return 0

    today = date.today()
    start_date = date(2015, 1, 1)
    total_rows = 0
    total_stats = 0

    for city in cities:
        if city not in CITY_COORDS:
            continue
        lat, lon = CITY_COORDS[city]
        print(f"\n[climate] Open-Meteo archive: {city} ({lat}, {lon})...")

        params = {
            "latitude": lat,
            "longitude": lon,
            "start_date": start_date.isoformat(),
            "end_date": (today - timedelta(days=1)).isoformat(),
            "daily": "temperature_2m_max",
            "temperature_unit": "fahrenheit",
            "timezone": "auto",
        }
        try:
            resp = requests.get(OPENMETEO_ARCHIVE_BASE, params=params, timeout=60)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            print(f"  [error] fetch failed: {exc}")
            continue

        daily = data.get("daily") or {}
        dates_list = daily.get("time") or []
        temps_list = daily.get("temperature_2m_max") or []

        stored = 0
        for date_str, temp_f in zip(dates_list, temps_list):
            if temp_f is None:
                continue
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO climate_history
                       (station, city, date, max_temp_f)
                       VALUES (?,?,?,?)""",
                    (city, city, date_str[:10], float(temp_f)),
                )
                stored += 1
            except Exception:
                pass
        conn.commit()
        total_rows += stored
        print(f"  {len(dates_list)} dates fetched, {stored} stored")

        n_stats = _compute_climate_stats(conn, city, city)
        total_stats += n_stats
        print(f"  {n_stats} monthly stats computed")
        time.sleep(_SLEEP_OTHER)

    print(f"[climate] Open-Meteo actuals: {total_rows} history rows, {total_stats} climate_stats rows")
    return total_rows


# ── forecast error stats ──────────────────────────────────────────────────────

def _compute_forecast_error_stats(conn: sqlite3.Connection) -> int:
    """Compute per-city/month/model forecast error stats from backfilled data."""
    rows = conn.execute("""
        SELECT f.city, CAST(substr(f.target_date,6,2) AS INT) as month,
               f.model_name, (f.predicted_high_f - s.actual_high_f) as error
        FROM forecasts f
        JOIN settlement_cache s
          ON s.city = f.city AND s.target_date = f.target_date
        WHERE f.predicted_high_f IS NOT NULL
          AND s.actual_high_f IS NOT NULL
    """).fetchall()

    # Group by (city, month, model)
    from collections import defaultdict
    import statistics
    groups: dict = defaultdict(list)
    for r in rows:
        groups[(r[0], r[1], r[2])].append(float(r[3]))

    stored = 0
    for (city, month, model), errors in groups.items():
        if len(errors) < 5:
            continue
        mean_e = statistics.mean(errors)
        std_e = statistics.stdev(errors) if len(errors) > 1 else abs(mean_e)
        try:
            conn.execute(
                """INSERT OR REPLACE INTO forecast_error_stats
                   (city, month, model, lead_bucket, mean_error_f, std_error_f, n)
                   VALUES (?,?,?,?,?,?,?)""",
                (city, month, model, "all", mean_e, std_e, len(errors)),
            )
            stored += 1
        except Exception:
            pass
    conn.commit()
    return stored


# ── all-dates forecasts mode ───────────────────────────────────────────────────

def backfill_forecasts_for_db_dates(conn: sqlite3.Connection) -> None:
    """Fetch forecasts for all city/date pairs already present in the DB."""
    rows = conn.execute(
        """SELECT DISTINCT city, target_date FROM kalshi_markets
           UNION
           SELECT DISTINCT city, target_date FROM polymarket_markets"""
    ).fetchall()
    city_dates = {(r["city"], r["target_date"]) for r in rows}
    if not city_dates:
        # Fall back to settlement_cache dates
        rows2 = conn.execute(
            "SELECT DISTINCT city, target_date FROM settlement_cache"
        ).fetchall()
        city_dates = {(r["city"], r["target_date"]) for r in rows2}
    backfill_forecasts(conn, city_dates)


# ── main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill real exchange data from Kalshi, Polymarket, Open-Meteo, and IEM ASOS"
    )
    parser.add_argument("--kalshi-only",     action="store_true")
    parser.add_argument("--polymarket-only", action="store_true")
    parser.add_argument("--forecasts-only",  action="store_true")
    parser.add_argument("--climate",         action="store_true",
                        help="Download 10+ years of IEM ASOS climate history and compute stats")
    parser.add_argument("--all",             action="store_true",
                        help="Run everything: Kalshi + Polymarket + forecasts + climate")
    parser.add_argument("--skip-candles",    action="store_true")
    args = parser.parse_args()

    # Initialize core DB schema (forecasts, settlement_cache, portfolio, etc.)
    from state.db import init_db
    init_db()

    conn = _get_conn()
    _create_tables(conn)
    _create_climate_tables(conn)

    city_dates: set[tuple[str, str]] = set()

    if args.climate and not args.all:
        backfill_climate(conn)
        _backfill_openmeteo_actuals(conn)
        n_actuals = _crossref_polymarket_actuals(conn)
        print(f"[backfill] Cross-ref: {n_actuals} polymarket markets now have actual_high_f")
        n_fe = _compute_forecast_error_stats(conn)
        print(f"[backfill] Computed {n_fe} forecast error stats rows")
    elif args.forecasts_only:
        backfill_forecasts_for_db_dates(conn)
        n_fe = _compute_forecast_error_stats(conn)
        print(f"[backfill] Computed {n_fe} forecast error stats rows")
    else:
        if not args.polymarket_only:
            city_dates |= backfill_kalshi(conn, skip_candles=args.skip_candles)

        if not args.kalshi_only:
            city_dates |= backfill_polymarket(conn, skip_candles=args.skip_candles)

        backfill_forecasts(conn, city_dates)
        n_fe = _compute_forecast_error_stats(conn)
        print(f"[backfill] Computed {n_fe} forecast error stats rows")

        if args.all:
            backfill_climate(conn)
            _backfill_openmeteo_actuals(conn)
            n_actuals = _crossref_polymarket_actuals(conn)
            print(f"[backfill] Cross-ref: {n_actuals} polymarket markets now have actual_high_f")

    conn.close()
    print("\n[backfill] Done.")


if __name__ == "__main__":
    main()
