"""
Weather Trading Bot — main entry point.

Runs one trading cycle (or loops on a schedule via autoloop).
The Brain orchestrates everything; main.py handles startup + data wiring.

Usage:
    python main.py --paper           # single paper cycle with real market data
    python main.py --paper --loop    # continuous paper trading
    python main.py --live --loop     # live trading (requires API keys)
    python main.py --calibrate       # run calibration cycle
    python main.py --dashboard       # start dashboard API server
"""

from __future__ import annotations

import fcntl
import os
import signal
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from runtime.repo_env import (
    DEFAULT_ENV_FILE,
    describe_warnings,
    load_repo_env,
    require_identity_vars,
)

REPO_ROOT = Path(__file__).resolve().parent
DATA_DIR = REPO_ROOT / "data"
DOTENV_PATH = DEFAULT_ENV_FILE
BOT_PID_PATH = DATA_DIR / "bot.pid"
LOOP_PID_PATH = DATA_DIR / "loop.pid"
HEALTH_PATH = DATA_DIR / "health.json"

REPO_ENV_STATUS = load_repo_env(env_file=DOTENV_PATH)
_ENV_WARNINGS_EMITTED = False

sys.path.insert(0, str(REPO_ROOT))

from shared.params import PARAMS
from state.db import init_db, assert_db_integrity, migrate_from_json, rotate_backup, DB_PATH
from strategy_router.brain import Brain
from risk.reconciliation import reconcile_positions

# Module-level lock file handle — held for the entire process lifetime once acquired.
_PID_LOCK_FH: "IO[str] | None" = None

# JSONL log path for paper-mode cycle reporting.
PAPER_RUN_LOG = DATA_DIR / "paper_run.jsonl"

# Separate DB for paper trading — keeps paper data isolated from live DB.
PAPER_DB_PATH = DATA_DIR / "paper_bot.db"

# Paper-mode parameter overrides — applied in run_once() when paper=True and live=False.
# Quality-over-quantity: tighter filters to match live trading discipline.
# These are applied via dataclasses.replace(); the PARAMS singleton is never mutated.
PAPER_PARAMS_OVERRIDES: dict = {
    # Price range: quality trades only — avoid extreme-probability noise
    "eff_price_min": 0.15,
    "eff_price_max": 0.85,
    "exec_price_min": 0.12,
    "exec_price_max": 0.88,
    # Market quality: require liquid markets with tight spreads
    "max_spread": 0.15,
    "max_side_cost": 0.88,
    "min_open_interest": 3,
    # Edge thresholds: match live thresholds for realistic simulation
    "cheap_bucket_price": 0.05,
    "cheap_bucket_edge_min": 0.06,
    "near_settlement_edge": 0.04,
    "medium_settlement_edge": 0.03,
    # Capacity: conservative positions, sized for real capital deployment
    "max_positions_per_city": 5,
    "max_position_usd": 100.0,
    "max_portfolio_var95_pct": 0.25,
    # Kelly sizing: Exp 2 validated — Kelly=0.25 gives +52.6% PnL, Sharpe 16→19
    "max_kelly_fraction": 0.25,            # Exp 2: both PnL and Sharpe improve monotonically (was 0.15)
    # Execution: require edge to cover round-trip costs with safety margin
    "round_trip_safety_factor": 1.5,
    # Signal filters: bracket=2.5 is the sweet spot balancing data collection vs quality
    # (autoresearch: 2.5 → Sharpe 19.7, WR 85%; 3.0 → Sharpe ~22 but fewer trades)
    "bracket_distance_min_f": 2.5,        # autoresearch: balances trade volume vs quality
    "min_executable_edge": 0.06,          # match live for quality signals
    # City exclusions: SEO has 4.59°F MAE (2.6× avg) — GFS specifically bad for Seoul
    "underperforming_cities_exclude": {"SEO"},
    # Risk limits: allow more paper positions for data collection
    "max_cluster_exposure_pct": 0.30,     # was 0.15
    "max_city_exposure_pct": 0.30,        # was 0.15
    # MAE penalty: halve city penalties in paper mode
    "city_mae_penalty_scale": 0.5,        # was 1.0 (adds 0.01-0.03 per city in live mode)
    # Position lifecycle: allow positions to run long enough to settle naturally
    "max_hold_hours": 120.0,              # live default is 48h — longer horizon for paper
    # Stale forecast: 48h gives positions time to reach settlement before eviction.
    # Entry gate (Phase 2) prevents entering if forecast is already > 24h old,
    # so positions can hold up to ~24h before stale_forecast fires.
    "stale_forecast_hours": 48.0,         # live default is 6h
    # Paper trading milestone at 48H: validate_settlements + daily_paper_check (see autoloop())
    # Pre-settlement exit disabled: paper mode has no liquidity risk, so let positions
    # run to WON/LOST settlement rather than exiting at <4h with EXITED_PRE_SETTLEMENT.
    "pre_settlement_exit_enabled": False,
}

# Eval-replay profile: live-realistic params used by the second select_signals pass.
# Values derived from Params() defaults in shared/params.py (Gate 1, Phase 4).
# Keys omitted here are the same in paper and live (max_spread=0.15,
# round_trip_safety_factor=1.5, max_position_usd=100.0).
EVAL_PARAMS_OVERRIDES: dict = {
    # Price range: live-realistic filters (stricter than paper)
    "eff_price_min": 0.30,              # paper: 0.15
    "eff_price_max": 0.70,              # paper: 0.85
    "exec_price_min": 0.30,             # paper: 0.12
    "exec_price_max": 0.75,             # paper: 0.88
    # Market quality: live-realistic liquidity requirements
    "max_side_cost": 0.85,              # paper: 0.88
    "min_open_interest": 20,            # paper: 3
    # Edge thresholds: live defaults
    "cheap_bucket_price": 0.15,         # paper: 0.05
    "cheap_bucket_edge_min": 0.12,      # paper: 0.06
    "near_settlement_edge": 0.08,       # paper: 0.04
    "medium_settlement_edge": 0.06,     # paper: 0.03
    # Capacity: live-realistic position limits
    "max_positions_per_city": 3,        # paper: 5
    "max_portfolio_var95_pct": 0.10,    # paper: 0.25
    # Kelly sizing: live default (validated 0.15 > 0.10 on train+test)
    "max_kelly_fraction": 0.15,         # paper: 0.25
    # Signal filters: live defaults
    "bracket_distance_min_f": 2.0,      # paper: 2.5
    "min_executable_edge": 0.05,        # paper: 0.06
    # City exclusions: empty — eval simulates live conditions (no paper-only exclusions)
    "underperforming_cities_exclude": set(),   # paper: {"SEO"}
    # Risk limits: live defaults
    "max_cluster_exposure_pct": 0.15,   # paper: 0.30
    "max_city_exposure_pct": 0.15,      # paper: 0.30
    # MAE penalty: full strength (live default)
    "city_mae_penalty_scale": 1.0,      # paper: 0.5
    # Position lifecycle: live defaults
    "max_hold_hours": 48.0,             # paper: 120.0
    "stale_forecast_hours": 24.0,       # paper: 48.0  (confirmed: 24h, not 25.0 default)
    "pre_settlement_exit_enabled": True,   # paper: False
}


def _handle_restart(pid_file: Path | None = None) -> None:
    """Kill any existing instance before starting.

    Reads the PID from pid_file (default: repo-local data/bot.pid), sends SIGTERM,
    waits briefly, then removes the file. Safe to call even when no pid_file exists.
    """
    if pid_file is None:
        pid_file = BOT_PID_PATH
    if not pid_file.exists():
        return
    try:
        pid = int(pid_file.read_text().strip())
        if pid and pid != os.getpid():
            os.kill(pid, signal.SIGTERM)
            time.sleep(2)
    except (ValueError, ProcessLookupError, PermissionError):
        pass  # process already gone or bad PID
    finally:
        try:
            pid_file.unlink(missing_ok=True)
        except Exception as _exc:
            import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)


def _acquire_pid_lock() -> None:
    """Acquire an exclusive process-level lock on the repo-local bot pidfile.

    Raises SystemExit(1) if another instance is already running.
    The lock is held until the process exits (OS releases it automatically).
    Calling this multiple times is safe — it's a no-op if already acquired.
    """
    global _PID_LOCK_FH
    if _PID_LOCK_FH is not None:
        return  # already held

    DATA_DIR.mkdir(exist_ok=True)
    fh = open(BOT_PID_PATH, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        # Check if the PID in the lockfile is actually alive
        try:
            existing_pid = int(fh.read().strip() or "0")
            if existing_pid > 0:
                try:
                    os.kill(existing_pid, 0)  # signal 0 = existence check
                    print(f"[main] Another instance running (PID {existing_pid}). Exiting.",
                          file=sys.stderr)
                    sys.exit(1)
                except ProcessLookupError:
                    # Process is dead — stale lockfile. Re-open and try again.
                    pass
        except (ValueError, OSError):
            pass
        fh.close()
        fh = open(BOT_PID_PATH, "w")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            print("[main] Another instance running. Exiting.", file=sys.stderr)
            sys.exit(1)

    fh.write(str(os.getpid()))
    fh.flush()
    _PID_LOCK_FH = fh  # keep reference alive to hold the lock


def _header(title: str) -> None:
    print(f"\n{'─' * 50}")
    print(f"  {title}")
    print(f"{'─' * 50}")


_REQUIRED_TABLES = (
    "portfolio", "positions", "forecasts", "predictions",
    "markets", "signal_log", "settlement_cache",
)


def _startup_self_test(conn) -> None:
    """Lightweight self-check at cycle start. Auto-repairs what it can.

    NEVER raises — any exception is logged and swallowed (bulkhead pattern).
    """
    try:
        # Check required tables exist
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        missing = [t for t in _REQUIRED_TABLES if t not in existing]
        if missing:
            print(f"[self_test] WARNING: missing tables: {missing}", file=sys.stderr)

        # Check portfolio singleton — auto-repair if absent
        row = conn.execute("SELECT id FROM portfolio WHERE id=1").fetchone()
        if row is None:
            bankroll_env = float(os.environ.get("BANKROLL", 10000.0))
            conn.execute(
                """INSERT INTO portfolio (id, bankroll, cash_available, total_pnl, updated_at)
                   VALUES (1, ?, ?, 0.0, ?)""",
                (bankroll_env, bankroll_env, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
            print(
                f"[self_test] WARNING: portfolio singleton was missing — recreated "
                f"with bankroll=${bankroll_env:.2f}",
                file=sys.stderr,
            )
    except Exception as exc:
        print(f"[self_test] self-test error (non-fatal): {exc}", file=sys.stderr)


def startup_checks(conn, live: bool = False) -> None:
    global _ENV_WARNINGS_EMITTED
    if not _ENV_WARNINGS_EMITTED:
        for warning in describe_warnings(REPO_ENV_STATUS):
            print(f"[env] WARNING: {warning}", file=sys.stderr)
        _ENV_WARNINGS_EMITTED = True
    if live:
        require_identity_vars(
            ("POLYMARKET_PRIVATE_KEY",),
            context="live mode",
            status=REPO_ENV_STATUS,
        )
    assert_db_integrity(conn)
    if live:
        _reconcile_on_startup(conn)
    _load_promoted_params(conn)
    _check_params_sanity(PARAMS)


def _load_promoted_params(conn) -> None:
    """No-op: promoted params are now loaded per-cycle into _cycle_params."""
    # Promoted params are applied in run_once() via load_promoted_params(conn, _cycle_params).
    # The global PARAMS singleton is never mutated.
    pass


def _reconcile_on_startup(conn) -> None:
    result = reconcile_positions(conn, exchange_positions=[], auto_correct=False)
    if result.critical_count > 0:
        print(
            f"[startup] WARNING: {result.critical_count} critical reconciliation "
            f"discrepancies found. Review positions before trading.",
            file=sys.stderr,
        )


def _check_params_sanity(params) -> None:
    assert 1 <= params.base_std_f <= 20, f"base_std_f out of range: {params.base_std_f}"
    assert 0 < params.taker_fee_pct < 0.10, f"taker_fee_pct looks wrong: {params.taker_fee_pct}"
    assert 0 < params.min_executable_edge < 0.50, f"min_executable_edge suspicious: {params.min_executable_edge}"
    weights = (
        params.router_w_sharpe
        + params.router_w_calibration
        + params.router_w_exec
        + params.router_w_dd
        + params.router_w_instability
    )
    assert abs(weights - 1.0) < 1e-6, f"Router weights don't sum to 1: {weights}"


def _fetch_markets(paper: bool = False) -> list:
    """Fetch markets from Kalshi and Polymarket. Returns empty list on error."""
    markets = []
    if os.environ.get("KALSHI_KEY_ID"):
        try:
            from clients.kalshi_client import fetch_all_weather_markets as fetch_kalshi
            km = fetch_kalshi()
            markets.extend(km)
            print(f"[main] kalshi: {len(km)} markets fetched")
        except Exception as exc:
            print(f"[main] kalshi fetch error: {exc}", file=sys.stderr)
    else:
        print("[main] kalshi: skipped (KALSHI_KEY_ID not set)")

    try:
        from clients.polymarket_client import fetch_all_weather_markets as fetch_poly
        pm = fetch_poly()
        markets.extend(pm)
        print(f"[main] polymarket: {len(pm)} markets fetched")
    except Exception as exc:
        print(f"[main] polymarket fetch error: {exc}", file=sys.stderr)

    # Fetch live orderbook depth (skip Polymarket CLOB in paper mode)
    _attach_orderbooks(markets, paper=paper)

    return markets


def _attach_orderbooks(markets: list, paper: bool = False) -> None:
    """Fetch and attach live orderbook depth to Kalshi/Polymarket markets.

    Adds an 'orderbook' key (list of {price, size_usd} dicts) to each
    market so that the execution pipeline uses real VWAP and depth
    instead of the fake _estimate_depth heuristic.

    In paper mode, Polymarket CLOB fetching is skipped (522 markets × 0.3s
    sleep = 2+ minutes wasted; heuristic depth is sufficient for paper).
    """
    import time as _time

    ob_count = 0
    for m in markets:
        if m.get("exchange") != "kalshi":
            continue
        ticker = m.get("ticker", "")
        if not ticker:
            continue
        try:
            from clients.kalshi_client import fetch_orderbook
            ob = fetch_orderbook(ticker)
            if ob:
                m["orderbook"] = ob
                ob_count += 1
            _time.sleep(0.3)  # rate-limit politeness
        except Exception as _exc:
            import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    # Fetch Polymarket CLOB orderbooks (sample in paper mode — heuristic depth is sufficient for most)
    if paper:
        import random as _random
        poly_markets = [m for m in markets if m.get("exchange") == "polymarket" and m.get("yes_token_id")]
        sample_size = max(1, len(poly_markets) // 5)  # sample 20% in paper mode
        sampled = _random.sample(poly_markets, min(sample_size, len(poly_markets)))
        markets_to_fetch = sampled
    else:
        markets_to_fetch = markets
    for m in markets_to_fetch:
        if m.get("exchange") != "polymarket":
            continue
        yes_token = m.get("yes_token_id")
        if not yes_token:
            continue
        try:
            from clients.polymarket_client import fetch_clob_orderbook
            yes_ob = fetch_clob_orderbook(yes_token)
            if yes_ob:
                asks = yes_ob.get("asks", [])
                bids = yes_ob.get("bids", [])

                # Fetch the actual NO token orderbook (separate CLOB book)
                no_token = m.get("no_token_id")
                no_ob = fetch_clob_orderbook(no_token) if no_token else None
                if no_ob:
                    no_asks = no_ob.get("asks", [])
                else:
                    no_asks = []

                m["orderbook"] = {
                    "yes": [{"price": a["price"], "size_usd": a["size"]} for a in asks],
                    "no": [{"price": a["price"], "size_usd": a["size"]} for a in no_asks],
                }
                if asks:
                    best_ask = min(a["price"] for a in asks)
                    if bids:
                        best_bid = max(b["price"] for b in bids)
                        m["market_price"] = (best_ask + best_bid) / 2.0
                        m["spread"] = round(best_ask - best_bid, 4)
                    else:
                        m["market_price"] = best_ask
                ob_count += 1
            time.sleep(0.3)
        except Exception as _exc:
            import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    if ob_count:
        print(f"[main] orderbooks: {ob_count} fetched")


def _persist_markets(markets: list, conn) -> None:
    """Upsert fetched markets into the DB before signal generation."""
    now = datetime.now(timezone.utc).isoformat()
    for m in markets:
        conn.execute(
            """INSERT OR REPLACE INTO markets
               (id, ticker, city, target_date, market_type, low_f, high_f,
                exchange, status, yes_token_id, no_token_id, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                m["id"], m["ticker"], m["city"], m["target_date"],
                m.get("market_type", "above"),
                m.get("low_f"), m.get("high_f"),
                m.get("exchange", "kalshi"),
                "open",
                m.get("yes_token_id"), m.get("no_token_id"),
                now,
            ),
        )
    conn.commit()
    print(f"[main] persisted {len(markets)} market(s) to DB")


def _fetch_one_forecast_pair(city: str, target_date: str, db_path: str, source_env: str = "paper") -> tuple:
    """Fetch forecasts for one city/date in a worker thread.

    Network-only: no DB writes. SQLite WAL supports only 5 reader slots; opening
    per-worker connections exhausts them and deadlocks the main connection.
    DB writes are done on the main thread after all workers complete.
    Returns (city, target_date, city_forecasts, ens) where ens may be None.
    """
    from clients.weather import fetch_all_models, fetch_gfs_ensemble
    city_forecasts = fetch_all_models(city, target_date)
    ens = fetch_gfs_ensemble(city, target_date)
    return city, target_date, city_forecasts, ens


def _fetch_forecasts(markets: list, conn, db_path: str | None = None, source_env: str = "paper") -> list:
    """Fetch weather forecasts for all unique (city, target_date) pairs.

    Cache misses are fetched in parallel (max 5 workers). Workers do network I/O
    only — no DB writes. All DB writes happen on the main thread (Pass 3) to avoid
    exhausting SQLite WAL's 5 reader slots and deadlocking the main connection.
    """
    from datetime import date as _date, timedelta
    from strategies.value_entry import CORE_CITIES
    import json as _json

    today = _date.today()
    today_str = today.isoformat()
    # Use max_forecast_horizon_days from PARAMS (set by cycle-level params via PAPER_PARAMS_OVERRIDES).
    # PARAMS singleton may be replaced at cycle start; read it here so the value is current.
    from shared.params import PARAMS as _PARAMS
    _horizon = getattr(_PARAMS, "max_forecast_horizon_days", 16)
    max_date_str = (today + timedelta(days=_horizon)).isoformat()
    forecasts = []
    seen: set = set()
    skipped_past = 0
    skipped_future = 0

    # --- Pass 1: classify each unique pair as cached or needs-fetch ---
    pairs_to_fetch: list[tuple[str, str]] = []  # (city, target_date)
    for m in markets:
        target_date = m.get("target_date")
        city = m.get("city")
        if not target_date or not city:
            continue
        if city not in CORE_CITIES:
            continue
        if target_date < today_str:
            skipped_past += 1
            continue
        if target_date > max_date_str:
            skipped_future += 1
            continue
        key = (city, target_date)
        if key in seen:
            continue
        seen.add(key)

        # 6h cache check — skip pairs that already have fresh data.
        # NOTE: Must use a Python-computed ISO cutoff (not SQLite's datetime()),
        # because fetched_at is stored as "2026-04-02T21:06:00+00:00" (T separator)
        # while SQLite datetime() returns "2026-04-02 21:06:00" (space separator).
        # String comparison treats T (0x54) > space (0x20), so the SQLite version
        # always considers every stored forecast "newer" than the cutoff, breaking
        # the cache TTL and causing forecasts to never be re-fetched.
        try:
            from datetime import timedelta as _td
            _cache_cutoff = (datetime.now(timezone.utc) - _td(hours=6)).isoformat()
            _fresh_rows = conn.execute(
                "SELECT * FROM forecasts WHERE city=? AND target_date=? AND fetched_at > ? "
                "AND (source_env=? OR source_env IS NULL) "
                "ORDER BY model_name ASC, fetched_at DESC",
                (city, target_date, _cache_cutoff, source_env),
            ).fetchall()
        except Exception:
            _fresh_rows = []

        _latest_by_model = []
        _seen_models = set()
        for _row in _fresh_rows:
            _mn = _row["model_name"]
            if _mn in _seen_models:
                continue
            _seen_models.add(_mn)
            _latest_by_model.append(_row)

        if _latest_by_model:
            try:
                from shared.types import ModelForecast
                for row in _latest_by_model:
                    members_json = row["ensemble_members_json"]
                    members = _json.loads(members_json) if members_json else []
                    forecasts.append(ModelForecast(
                        model_name=row["model_name"],
                        city=row["city"],
                        target_date=row["target_date"],
                        predicted_high_f=row["predicted_high_f"],
                        predicted_low_f=row["predicted_low_f"],
                        confidence=row["confidence"],
                        run_id=row["run_id"] or "",
                        publish_time=row["publish_time"] or "",
                        source_url=row["source_url"] or "",
                        fetched_at=row["fetched_at"],
                        ensemble_members_f=members,
                    ))
            except Exception as exc:
                print(f"[main] cache load error for ({city}, {target_date}): {exc}", file=sys.stderr)
                pairs_to_fetch.append((city, target_date))
        else:
            pairs_to_fetch.append((city, target_date))

    # --- Pass 2: fetch cache misses in parallel (max 5 workers) ---
    if pairs_to_fetch:
        if db_path is None:
            db_path = str(DB_PATH)
        fetch_results: list[tuple] = []
        with ThreadPoolExecutor(max_workers=5) as pool:
            future_map = {
                pool.submit(_fetch_one_forecast_pair, city, target_date, db_path, source_env): (city, target_date)
                for city, target_date in pairs_to_fetch
            }
            for future in as_completed(future_map):
                try:
                    fetch_results.append(future.result())
                except Exception as exc:
                    city, target_date = future_map[future]
                    print(f"[main] forecast error for ({city}, {target_date}): {exc}", file=sys.stderr)

        # --- Pass 3: store fetched forecasts to DB and collect (single-threaded, main conn) ---
        from clients.weather import _store_forecast as _sf
        for city, target_date, city_forecasts, ens in fetch_results:
            for fc in city_forecasts:
                try:
                    _sf(fc, conn, source_env=source_env)
                except Exception as _exc:
                    import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)
            forecasts.extend(city_forecasts)
            if ens and ens.get("members"):
                conn.execute(
                    """UPDATE forecasts
                       SET ensemble_members_json = ?
                       WHERE city = ? AND target_date = ?
                         AND model_name IN ('GFS', 'NOAA_NWS')
                         AND (ensemble_members_json IS NULL OR ensemble_members_json = '[]')""",
                    (_json.dumps(ens["members"]), city, target_date)
                )
                print(
                    f"[ensemble] {city}/{target_date}: {ens['count']} members  "
                    f"mean={ens['mean']:.1f}°F  std={ens['std']:.1f}°F  "
                    f"p10={ens['p10']:.1f}°F  p90={ens['p90']:.1f}°F"
                )
                for fc in city_forecasts:
                    if fc.model_name in ("GFS", "NOAA_NWS") and not fc.ensemble_members_f:
                        fc.ensemble_members_f = ens["members"]
        conn.commit()

    print(
        f"[main] {len(forecasts)} forecast(s) for {len(seen)} city/date pair(s)"
        f" (skipped {skipped_past} past, {skipped_future} too-far-future)"
    )

    # For markets settling today, also fetch HRRR hourly nowcast
    from datetime import date as _date_cls
    _today_str = _date_cls.today().isoformat()
    _hrrr_cities_done: set = set()

    for m in markets:
        city      = m.get("city", "")
        t_date    = m.get("target_date", "")
        if t_date != _today_str or city in _hrrr_cities_done:
            continue
        _hrrr_cities_done.add(city)

        try:
            from clients.hrrr import fetch_hrrr_nowcast
            from shared.types import ModelForecast
            nowcast = fetch_hrrr_nowcast(city, t_date)
            if nowcast and nowcast.get("hrrr_high_f") is not None:
                hrrr_fc = ModelForecast(
                    model_name="HRRR",
                    city=city,
                    target_date=t_date,
                    predicted_high_f=float(nowcast["hrrr_high_f"]),
                    run_id=datetime.now(timezone.utc).strftime("%Y%m%d%H"),
                    publish_time=datetime.now(timezone.utc).isoformat(),
                    source_url="hrrr_openmeteo",
                    fetched_at=datetime.now(timezone.utc).isoformat(),
                )
                forecasts.append(hrrr_fc)
                _store_hrrr_forecast(hrrr_fc, conn, source_env=source_env)
                print(
                    f"[hrrr] {city}/{t_date}: {nowcast['hrrr_high_f']:.1f}°F "
                    f"(source={nowcast['source']}, "
                    f"hrs_remaining={nowcast.get('hours_remaining', '?')})"
                )
        except Exception as exc:
            print(f"[hrrr] {city} error: {exc}", file=sys.stderr)

    return forecasts


def _store_hrrr_forecast(fc: "ModelForecast", conn, source_env: str = "paper") -> None:
    """Persist a HRRR forecast to the forecasts table.

    Uses INSERT OR IGNORE so that duplicate (city, target_date, model_name, run_id)
    rows are silently skipped (dedup index exists in schema). Real errors propagate.
    """
    conn.execute(
        """INSERT OR IGNORE INTO forecasts
           (city, target_date, model_name, predicted_high_f,
            run_id, publish_time, source_url, fetched_at, source_env)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (fc.city, fc.target_date, fc.model_name, fc.predicted_high_f,
         fc.run_id, fc.publish_time, fc.source_url, fc.fetched_at, source_env)
    )
    conn.commit()


def _print_config() -> None:
    """Print active configuration at startup so user knows what's running."""
    env_exists   = DOTENV_PATH.exists()
    bankroll     = float(os.environ.get("BANKROLL", 1000.0))
    loss_limit   = float(os.environ.get("DAILY_LOSS_LIMIT", 50.0))
    interval     = int(os.environ.get("POLL_INTERVAL_S", 300))
    noaa_token   = "set" if os.environ.get("NOAA_CDO_TOKEN") else "MISSING (settlement uses IEM fallback)"
    kalshi_key   = "set" if os.environ.get("KALSHI_KEY_ID") else "not set (only needed for live trading)"

    _header("CONFIG")
    print(f"  env file         {DOTENV_PATH.name} {'found' if env_exists else 'NOT found — using defaults'}")
    print(f"  Bankroll         ${bankroll:.2f}")
    print(f"  Daily loss limit ${loss_limit:.2f}")
    print(f"  Poll interval    {interval}s")
    print(f"  NOAA CDO token   {noaa_token}")
    print(f"  Kalshi API key   {kalshi_key}")
    for warning in describe_warnings(REPO_ENV_STATUS):
        print(f"  Warning          {warning}")


def _settle_expired_positions(conn, open_positions: list[dict]) -> tuple[dict, list[dict]]:
    """
    For each open position whose target_date has passed, fetch actual
    settlement temperature and return settlement results for brain.run_cycle().

    Improvements over naive loop:
    - Batches API calls by (city, target_date) — one fetch per unique pair
    - Retries each fetch up to 3 times with exponential backoff (1s, 3s, 9s)
    - Collects stale positions (>3 days old, settlement failed) for force-close
      via brain._process_exit (unified PnL path with consistent accounting)

    Returns: (results, force_close_positions)
      results: {position_id: {"won": bool, "actual_high_f": float}}
      force_close_positions: list of position dicts to be force-closed by brain
    """
    from clients.nws_settlement import fetch_settlement, SettlementError
    from datetime import date, timedelta
    import time as _time

    results = {}
    force_close_positions: list[dict] = []
    today = date.today()
    stale_cutoff = (today - timedelta(days=3)).isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()

    # --- Step 1: Build unique (city, target_date) pairs to fetch ---
    # Group all expired positions by (city, td) to avoid duplicate API calls.
    expired: list[dict] = []
    for pos in open_positions:
        td = pos.get("target_date", "")
        try:
            if date.fromisoformat(td) >= today:
                continue  # not yet settled
        except ValueError:
            continue
        expired.append(pos)

    # Prefetch settlement data for each unique (city, date) pair
    settlement_cache: dict[tuple, float | None] = {}
    seen_pairs: set[tuple] = set()
    for pos in expired:
        city = pos.get("city", "")
        td = pos.get("target_date", "")
        key = (city, td)
        if key in seen_pairs:
            continue
        seen_pairs.add(key)

        # Check DB cache first
        cached = conn.execute(
            "SELECT actual_high_f FROM settlement_cache WHERE city=? AND target_date=?",
            (city, td)
        ).fetchone()
        if cached:
            settlement_cache[key] = float(cached["actual_high_f"])
            continue

        # Fetch with retry (1s, 3s, 9s backoff)
        fetched = None
        last_exc = None
        for attempt, delay in enumerate([0, 1, 3]):
            if delay:
                _time.sleep(delay)
            try:
                result = fetch_settlement(city, td)
                fetched = result["actual_high_f"]
                conn.execute(
                    """INSERT OR REPLACE INTO settlement_cache
                       (city, target_date, actual_high_f, station, fetched_at)
                       VALUES (?, ?, ?, 'NWS', ?)""",
                    (city, td, fetched, now_iso)
                )
                conn.commit()
                print(f"[settle] {city}/{td}: actual high = {fetched:.1f}°F")
                break
            except (SettlementError, KeyError, Exception) as exc:
                last_exc = exc
                print(
                    f"[settle] {city}/{td} attempt {attempt + 1}/3 failed: {exc}",
                    file=sys.stderr,
                )

        settlement_cache[key] = fetched  # None if all retries failed

    # --- Step 2: Resolve positions ---
    for pos in expired:
        city        = pos.get("city", "")
        td          = pos.get("target_date", "")
        pos_id      = pos.get("id")
        high_f      = pos.get("high_f")
        low_f       = pos.get("low_f")
        market_type = pos.get("market_type", "above")
        side        = pos.get("side", "YES")
        size_usd    = float(pos.get("size_usd") or 0.0)

        actual_high = settlement_cache.get((city, td))

        if actual_high is None:
            # Settlement failed. Collect stale positions (>3 days old) for
            # force-close via brain._process_exit (unified PnL + accounting path).
            if td < stale_cutoff and pos.get("status") in ("OPENED", "HOLDING"):
                force_close_positions.append(dict(pos))
                print(
                    f"[settle] queuing stale position {pos_id} {city}/{td} "
                    f"for force-close via brain (settlement_timeout, size=${size_usd:.2f})"
                )
            continue

        if market_type == "above":
            outcome = 1.0 if actual_high >= high_f else 0.0
        elif market_type == "below":
            outcome = 1.0 if actual_high < high_f else 0.0
        elif market_type == "band" and low_f is not None:
            outcome = 1.0 if (low_f <= actual_high < high_f) else 0.0
        else:
            outcome = 0.0

        won = (outcome == 1.0) if side == "YES" else (outcome == 0.0)
        results[pos_id] = {"won": won, "actual_high_f": actual_high}
        print(f"[settle] position {pos_id} {city}/{td} → {'WON' if won else 'LOST'} "
              f"(actual={actual_high:.1f}°F, threshold={high_f}°F, type={market_type})")

    return results, force_close_positions


def run_diagnose() -> None:
    """Test all external APIs and DB connectivity."""
    _header("DIAGNOSE")

    print("\n[1] Kalshi — connectivity")
    try:
        import requests
        r = requests.get("https://trading-api.kalshi.com/trade-api/v2/exchange/status", timeout=5)
        print(f"  OK  status={r.status_code}")
    except Exception as exc:
        print(f"  FAIL  {exc}")

    print("\n[1b] Kalshi — live weather market fetch")
    try:
        from clients.kalshi_client import fetch_all_weather_markets as _k
        km = _k()
        if km:
            print(f"  {len(km)} future weather markets found")
            for m in km[:5]:
                print(f"     {m['ticker']:<38} {m['city']}  {m['target_date']}  price={m['market_price']:.2f}")
            if len(km) > 5:
                print(f"     ... and {len(km)-5} more")
        else:
            print("  0 markets — Kalshi may have no active weather series today")
            print("  The bot will try keyword search automatically during --paper")
    except Exception as exc:
        print(f"  FAIL  {exc}")

    print("\n[2] Open-Meteo — weather forecast")
    try:
        from clients.weather import fetch_and_store
        conn = init_db()
        from datetime import date, timedelta
        td = (date.today() + timedelta(days=2)).isoformat()
        fs = fetch_and_store("NYC", td, conn)
        print(f"  OK  {len(fs)} model forecast(s) for NYC/{td}")
    except Exception as exc:
        print(f"  FAIL  {exc}")

    print("\n[3] SQLite DB")
    try:
        conn = init_db()
        assert_db_integrity(conn)
        print(f"  OK  {DB_PATH}")
    except Exception as exc:
        print(f"  FAIL  {exc}")

    print("\n[4] Polymarket — connectivity")
    try:
        import requests
        r = requests.get("https://gamma-api.polymarket.com/markets?limit=1", timeout=5)
        print(f"  OK  status={r.status_code}")
    except Exception as exc:
        print(f"  FAIL  {exc}")

    print("\n[4b] Polymarket — live weather market fetch")
    try:
        from clients.polymarket_client import fetch_all_weather_markets as _p
        pm = _p()
        if pm:
            print(f"  {len(pm)} future weather markets found")
            for m in pm[:3]:
                print(f"     {m['city']}  {m['target_date']}  price={m['market_price']:.2f}")
        else:
            print("  0 future markets on Polymarket today")
    except Exception as exc:
        print(f"  FAIL  {exc}")

    print("\n[5] NOAA settlement (IEM fallback)")
    try:
        from clients.nws_settlement import fetch_settlement
        from datetime import date, timedelta
        td = (date.today() - timedelta(days=3)).isoformat()
        r = fetch_settlement("NYC", td)
        print(f"  OK  NYC/{td}: {r['actual_high_f']:.1f}°F (source={r['source']})")
    except Exception as exc:
        print(f"  FAIL  {exc}")

    print()


def run_strategy_stats() -> None:
    """Show per-strategy performance: trades, win rate, total PnL from settled positions."""
    conn = init_db()

    # Settled trades from trade_outcomes (has strategy_name since Phase 1)
    settled = conn.execute("""
        SELECT
            COALESCE(strategy_name, 'unknown') AS strategy,
            COUNT(*) AS trades,
            SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
            SUM(pnl) AS total_pnl,
            AVG(pnl) AS avg_pnl
        FROM trade_outcomes
        GROUP BY COALESCE(strategy_name, 'unknown')
        ORDER BY total_pnl DESC
    """).fetchall()

    # Open/unsettled positions from positions table
    open_by_strategy = conn.execute("""
        SELECT
            COALESCE(strategy_name, 'unknown') AS strategy,
            COUNT(*) AS open_count,
            SUM(size_usd) AS open_exposure
        FROM positions
        WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE',
                             'EXITED_STOP','EXITED_PRE_SETTLEMENT')
        GROUP BY COALESCE(strategy_name, 'unknown')
    """).fetchall()
    open_map = {r["strategy"]: dict(r) for r in open_by_strategy}
    conn.close()

    header = f"{'Strategy':<20} {'Trades':>6} {'Win%':>6} {'Avg PnL':>9} {'Total PnL':>10} {'Open':>5} {'Exposure':>10}"
    print(header)
    print("-" * len(header))

    all_strategies = sorted(
        {r["strategy"] for r in settled} | set(open_map.keys())
    )
    if not all_strategies:
        print("  No data yet — run paper cycles to accumulate trade outcomes.")
        return

    for strat in all_strategies:
        row = next((r for r in settled if r["strategy"] == strat), None)
        trades = row["trades"] if row else 0
        wins = row["wins"] if row else 0
        total_pnl = row["total_pnl"] or 0.0 if row else 0.0
        avg_pnl = row["avg_pnl"] or 0.0 if row else 0.0
        win_pct = (wins / trades * 100) if trades else 0.0

        op = open_map.get(strat, {})
        open_count = op.get("open_count", 0)
        open_exp = op.get("open_exposure") or 0.0
        print(f"{strat:<20} {trades:>6} {win_pct:>5.0f}% {avg_pnl:>+9.2f} "
              f"{total_pnl:>+10.2f} {open_count:>5} {open_exp:>+9.2f}")


def run_city_stats() -> None:
    """Print per-city win rate and PnL from settled positions."""
    conn = init_db()
    rows = conn.execute("""
        SELECT city,
               COUNT(*) as trades,
               SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as wins,
               AVG(realized_pnl) as avg_pnl,
               SUM(realized_pnl) as total_pnl
        FROM positions
        WHERE status IN ('WON', 'LOST')
        GROUP BY city
        ORDER BY avg_pnl DESC
    """).fetchall()
    conn.close()

    if not rows:
        print("No settled positions yet.")
        return

    header = f"{'City':<6} {'Trades':>6} {'Win%':>6} {'Avg PnL':>9} {'Total PnL':>10}"
    print(header)
    print("-" * len(header))
    for r in rows:
        city = r["city"] or "?"
        trades = r["trades"] or 0
        wins = r["wins"] or 0
        avg_pnl = r["avg_pnl"] or 0.0
        total_pnl = r["total_pnl"] or 0.0
        win_pct = (wins / trades * 100) if trades else 0.0
        flag = "  ← ?" if avg_pnl < -0.10 else ""
        print(f"{city:<6} {trades:>6} {win_pct:>5.0f}% {avg_pnl:>+9.2f} {total_pnl:>+10.2f}{flag}")


def _compute_position_unrealized(pos) -> dict:
    """Compute unrealized PnL metrics for a single open position.

    Returns a dict with keys: unrealized, if_won, if_lost, expected, edge, current_price.
    Uses current_price from DB if available, else entry_price (unrealized=0).
    """
    entry = float(pos["entry_price"] or 0.5)
    cp = pos["current_price"]
    current = float(cp) if cp is not None else entry
    size = float(pos["size_usd"] or 0.0)
    side = pos["side"] or "YES"
    fair = float(pos["fair_value_at_entry"] or entry)

    contracts = size / entry if entry > 0 else 0.0
    if side == "YES":
        unrealized = contracts * (current - entry)
        if_won = size * (1.0 / entry - 1.0) if entry > 0 else 0.0
        if_lost = -size
        expected = fair * if_won + (1 - fair) * if_lost
        edge = fair - current
    else:
        unrealized = contracts * ((1 - current) - (1 - entry))
        if_won = size * (1.0 / entry - 1.0) if entry > 0 else 0.0
        if_lost = -size
        expected = (1 - fair) * if_won + fair * if_lost
        edge = (1 - fair) - current

    return {
        "unrealized": unrealized,
        "if_won": if_won,
        "if_lost": if_lost,
        "expected": expected,
        "edge": edge,
        "current_price": current if cp is not None else None,
    }


def run_status(paper: bool = False) -> None:
    """Show current portfolio and open positions with unrealized PnL."""
    from risk.guards import hours_to_settlement
    conn = init_db(PAPER_DB_PATH if paper else None)
    _header("STATUS" + (" [PAPER]" if paper else ""))

    row = conn.execute("SELECT * FROM portfolio WHERE id=1").fetchone()
    bankroll = 0.0
    if row:
        bankroll = float(row["bankroll"] or 0.0)
        print(f"  Bankroll         ${bankroll:.2f}")
        print(f"  Cash available   ${row['cash_available']:.2f}")
        print(f"  Total PnL        ${row['total_pnl'] or 0:.2f}")

    positions = conn.execute(
        """SELECT * FROM positions
           WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE',
                                'EXITED_STOP','EXITED_PRE_SETTLEMENT')
           ORDER BY opened_at DESC"""
    ).fetchall()
    print(f"\n  Open Positions: {len(positions)}")

    total_unrealized = 0.0
    for p in positions:
        m = _compute_position_unrealized(p)
        total_unrealized += m["unrealized"]
        cp_str = f"{m['current_price']:.3f}" if m["current_price"] is not None else "n/a"
        unreal_str = f"{m['unrealized']:+.2f}" if p["current_price"] is not None else "n/a"
        print(f"    {str(p['ticker']):<30} {p['side']:<4} ${p['size_usd']:.0f}  "
              f"entry={p['entry_price']:.3f}  cur={cp_str}  unrealized=${unreal_str}  "
              f"exp=${m['expected']:+.2f}  status={p['status']}")

    closed = conn.execute(
        "SELECT COUNT(*), SUM(realized_pnl) FROM positions WHERE realized_pnl IS NOT NULL"
    ).fetchone()
    realized_pnl = float(closed[1] or 0.0)
    print(f"\n  Closed Positions: {closed[0] or 0}  Total realized PnL: ${realized_pnl:.2f}")
    print(f"\n  Unrealized PnL:  ${total_unrealized:+.2f}  (across {len(positions)} open positions)")
    print(f"  Portfolio MTM:   ${bankroll + total_unrealized:.2f}  (bankroll + mark-to-market)")


def run_positions_detail(paper: bool = False) -> None:
    """Show all open positions with unrealized PnL, hold metrics, and recommendation."""
    from datetime import datetime, timezone
    from risk.guards import hours_to_settlement
    conn = init_db(PAPER_DB_PATH if paper else None)
    _header("POSITIONS DETAIL" + (" [PAPER]" if paper else ""))

    positions = conn.execute(
        """SELECT * FROM positions
           WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE',
                                'EXITED_STOP','EXITED_PRE_SETTLEMENT')
           ORDER BY target_date, city"""
    ).fetchall()

    if not positions:
        print("  No open positions.")
        return

    now_utc = datetime.now(timezone.utc)
    hdr = (f"{'ID':>6}  {'City':<5} {'Date':<10} {'Side':<4} {'Size':>6}  "
           f"{'Entry':>6} {'Cur':>6} {'Unrealized':>10} {'IfWon':>8} {'IfLost':>8} "
           f"{'ExpPnL':>8} {'Edge':>7} {'Hold':>5} {'Lead':>5}  {'Rec':<10}")
    print(hdr)
    print("-" * len(hdr))

    total_unrealized = 0.0
    total_expected = 0.0

    for p in positions:
        m = _compute_position_unrealized(p)
        total_unrealized += m["unrealized"]
        total_expected += m["expected"]

        cp_str = f"{m['current_price']:.3f}" if m["current_price"] is not None else "  n/a"
        unreal_str = f"${m['unrealized']:+.2f}" if p["current_price"] is not None else "   n/a"

        # Hold hours
        hold_str = "n/a"
        if p["opened_at"]:
            try:
                opened = datetime.fromisoformat(p["opened_at"])
                hold_h = (now_utc - opened).total_seconds() / 3600.0
                hold_str = f"{hold_h:.0f}h"
            except Exception:
                pass

        # Lead hours to settlement
        hours_left = hours_to_settlement(p["target_date"], p["city"])
        lead_str = f"{hours_left:.0f}h" if hours_left is not None else "n/a"

        # Recommendation
        if m["expected"] > 1.0:
            rec = "HOLD"
        elif m["edge"] < -0.05:
            rec = "EXIT_LOSS"
        elif m["unrealized"] > 0.10 * float(p["size_usd"] or 1.0):
            rec = "TAKE_PROFIT"
        else:
            rec = "HOLD"

        print(f"{p['id']:>6}  {str(p['city']):<5} {p['target_date']:<10} {p['side']:<4} "
              f"${p['size_usd']:>5.0f}  "
              f"{p['entry_price']:>6.3f} {cp_str:>6} {unreal_str:>10} "
              f"${m['if_won']:>7.2f} ${m['if_lost']:>7.2f} "
              f"${m['expected']:>+7.2f} {m['edge']:>+7.3f} "
              f"{hold_str:>5} {lead_str:>5}  {rec:<10}")

    print("-" * len(hdr))
    print(f"  Total unrealized: ${total_unrealized:+.2f}  "
          f"Total expected PnL: ${total_expected:+.2f}  "
          f"Positions: {len(positions)}")


def run_once(paper: bool = True, live: bool = False, cycle_number: int = 0, conn=None) -> dict:
    """
    Run a single trading cycle.

    paper=True  → fetch real market data, execute paper trades (log to DB only)
    live=True   → fetch real data AND place real exchange orders
    cycle_number: used to tag cycle_history rows (0 = single run, >0 = loop cycle)
    conn: optional existing DB connection; when provided, init_db() and
          _acquire_pid_lock() are skipped (autoloop already holds both).
    """
    # Only acquire PID lock and open a new connection in standalone mode.
    # autoloop() already holds the PID lock and passes its connection.
    _cycle_start = time.time()
    if conn is None:
        _acquire_pid_lock()
        conn = init_db(PAPER_DB_PATH if (paper and not live) else None)

    migrate_from_json()
    _startup_self_test(conn)

    dry_run = False  # execution is controlled by executor choice (Paper vs Kalshi), not this flag

    # Apply BANKROLL from env only if DB was just initialised with the default $1000
    bankroll_env = float(os.environ.get("BANKROLL", 1000.0))
    row = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()
    if row and abs(float(row["bankroll"]) - 1000.0) < 0.01 and abs(bankroll_env - 1000.0) > 0.01:
        conn.execute(
            "UPDATE portfolio SET bankroll=?, cash_available=?, updated_at=? WHERE id=1",
            (bankroll_env, bankroll_env, datetime.now(timezone.utc).isoformat())
        )
        conn.commit()
        print(f"  Bankroll set from .env: ${bankroll_env:.2f}")

    startup_checks(conn, live=live)

    # Rotate backup before each cycle (non-critical)
    try:
        _active_db_path = PAPER_DB_PATH if (paper and not live) else DB_PATH
        rotate_backup(_active_db_path, n_keep=5, conn=conn)
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    # Build per-cycle params: copy defaults then overlay any promoted experiment values.
    # This ensures the global PARAMS singleton is never mutated at runtime.
    from dataclasses import replace as _replace
    _cycle_params = _replace(PARAMS)

    # Record kill-switch state every cycle startup (permanent audit trail).
    _auto_promo_enabled = os.environ.get("AUTO_PROMOTION_ENABLED", "false").lower() == "true"
    try:
        from state.audit import write_audit_event as _write_audit
        _write_audit(
            conn,
            actor="system",
            action="kill_switch_state",
            target_type="env_var",
            target_id="AUTO_PROMOTION_ENABLED",
            after_value=_auto_promo_enabled,
            reason="recorded at cycle startup",
        )
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("audit write failed: %s", _exc)

    try:
        if _auto_promo_enabled:
            from research.autoresearch import load_promoted_params
            load_promoted_params(conn, _cycle_params)
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    # Paper mode: widen all filters for maximum data generation.
    # Applied ONLY to _cycle_params — never mutates the PARAMS singleton.
    if paper and not live:
        _cycle_params = _replace(_cycle_params, **PAPER_PARAMS_OVERRIDES)

    # Load promoted experiment champion (rare — only after human-approved promotion)
    try:
        from experiments.shadow import load_champion_override
        _champ_ov = load_champion_override()
        if _champ_ov:
            _cycle_params = _replace(_cycle_params, **_champ_ov)
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    from execution.exchange_executor import PaperExecutor
    if live:
        from execution.exchange_executor import PolymarketExecutor
        try:
            executor = PolymarketExecutor()
        except (ValueError, ImportError) as exc:
            print(f"[main] Cannot start live mode: {exc}", file=sys.stderr)
            raise
    else:
        executor = PaperExecutor()

    brain = Brain(conn=conn, params=_cycle_params, dry_run=dry_run, executor=executor, paper_mode=(paper and not live))

    _run_type = "live" if live else ("paper" if paper else "test")
    _cycle_id = None
    _cycle_status = "open"
    _cycle_error = None
    try:
        from core.provenance import create_cycle, close_cycle
        _cycle_id = create_cycle(conn, _run_type, _cycle_params, cycle_number=cycle_number)
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)
    brain._current_cycle_id = _cycle_id
    brain._source_env = _run_type
    # Align brain's cycle_number with the external counter so opportunity_audit,
    # signal_log, and component_health rows share the same cycle_number as
    # cycle_ledger.  Without this, brain reads the PREVIOUS cycle's number from
    # health.json and all writes are off by one.
    if cycle_number > 0:
        brain._cycle_number = cycle_number

    try:
        if paper or live:
            markets = _fetch_markets(paper=paper and not live)
            if live:
                poly_markets = [m for m in markets if m.get("exchange") == "polymarket"]
                n_skipped = len(markets) - len(poly_markets)
                if n_skipped:
                    print(f"[main] live mode: {n_skipped} non-Polymarket markets excluded")
                markets = poly_markets
            _persist_markets(markets, conn)
            _active_db_path = str(PAPER_DB_PATH if (paper and not live) else DB_PATH)
            forecasts = _fetch_forecasts(markets, conn, db_path=_active_db_path, source_env=_run_type)
        else:
            markets = []
            forecasts = []

        open_positions = _load_open_positions(conn)
        # Point settlement cache at correct DB for paper mode
        if paper and not live:
            import clients.nws_settlement as _nws
            _nws._DB_PATH_OVERRIDE = PAPER_DB_PATH
        settlement_results, force_close_positions = _settle_expired_positions(conn, open_positions)
        open_positions = _load_open_positions(conn)

        summary = brain.run_cycle(
            markets=markets,
            forecasts=forecasts,
            open_positions=open_positions,
            settlement_results=settlement_results,
            force_close_positions=force_close_positions,
        )
        # Inject counts that brain.run_cycle() doesn't track
        summary["markets_fetched"] = len(markets)
        summary["forecasts_fetched"] = len(forecasts)

        # Resolve outstanding prediction outcomes for calibration learning loop
        _calibrator_resolved = 0
        try:
            from research.calibrator import _resolve_outstanding, _load_resolved_predictions
            _rows = _load_resolved_predictions(conn)
            _calibrator_resolved = _resolve_outstanding(conn, _rows)
            if _calibrator_resolved:
                print(f"[main] calibrator: resolved {_calibrator_resolved} new prediction outcome(s)")
            from state.db import record_component_health as _rch
            _rch(conn, cycle_number, "calibrator", "ran",
                 detail=f"resolved={_calibrator_resolved}",
                 cycle_id=_cycle_id)
        except Exception as exc:
            try:
                from state.db import record_component_health as _rch
                _rch(conn, cycle_number, "calibrator", "failed",
                     detail=str(exc)[:120],
                     cycle_id=_cycle_id)
            except Exception:
                pass

        # Auto-experiment: trigger autoresearch when 10+ new settlements have
        # accumulated since the last experiment run.
        try:
            if _auto_promo_enabled:
                _maybe_run_autoresearch(conn)
            from state.db import record_component_health as _rch
            _rch(conn, cycle_number, "autoresearch", "ran",
                 detail="trigger_checked",
                 cycle_id=_cycle_id)
        except Exception as exc:
            print(f"[main] autoresearch trigger error: {exc}", file=sys.stderr)
            try:
                from state.db import record_component_health as _rch
                _rch(conn, cycle_number, "autoresearch", "failed",
                     detail=str(exc)[:120],
                     cycle_id=_cycle_id)
            except Exception:
                pass

        # Propagate rejection counts from brain into summary for DB storage
        summary["rejection_counts"] = summary.get("cycle_rejection_counts", {})

        # Enrich summary with bankroll and open position count so autoloop()
        # doesn't need a separate DB read via its persistent _loop_conn.
        try:
            _br = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()
            summary["bankroll"] = float(_br["bankroll"]) if _br else 0.0
        except Exception:
            summary["bankroll"] = 0.0
        try:
            summary["open_positions_count"] = conn.execute(
                "SELECT COUNT(*) FROM positions WHERE status NOT IN "
                "('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"
            ).fetchone()[0]
        except Exception:
            summary["open_positions_count"] = 0

        # Early warning: write cycle_history row and health.json
        summary["cycle_id"] = _cycle_id
        _write_cycle_metrics(conn, summary, cycle_number)

        # Paper-mode JSONL reporting for post-run diagnostics
        if paper and not live:
            _append_paper_run_log(summary, cycle_number, time.time() - _cycle_start)

        _cycle_status = "closed"
        return summary
    except Exception as _run_exc:
        _cycle_status = "failed"
        _cycle_error = str(_run_exc)[:500]
        raise
    finally:
        try:
            if _cycle_id:
                from core.provenance import close_cycle
                close_cycle(conn, _cycle_id, status=_cycle_status, error_text=_cycle_error)
        except Exception as _exc:
            import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)


def _append_paper_run_log(summary: dict, cycle_number: int, duration_s: float) -> None:
    """Append one JSONL entry to PAPER_RUN_LOG. Best-effort — never raises."""
    import json as _json
    try:
        entry = {
            "cycle_number": cycle_number,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "duration_s": round(duration_s, 2),
            "signals_generated": summary.get("signals_generated", 0),
            "executed": summary.get("executed", 0),
            "exits": summary.get("exits", 0),
            "bankroll": summary.get("bankroll", 0.0),
            "markets_fetched": summary.get("markets_fetched", 0),
            "forecasts_fetched": summary.get("forecasts_fetched", 0),
            "open_positions": summary.get("open_positions_count", 0),
        }
        PAPER_RUN_LOG.parent.mkdir(exist_ok=True)
        with PAPER_RUN_LOG.open("a") as fh:
            fh.write(_json.dumps(entry) + "\n")
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)


def _generate_run_summary(log_file: "Path | None" = None) -> dict:
    """Aggregate statistics from the JSONL paper run log.

    Returns a dict with total_cycles, total_signals, total_trades, total_exits,
    avg_duration_s, final_bankroll, and start/end timestamps.
    Returns zeroed dict if log is missing or empty.
    """
    import json as _json
    path = log_file or PAPER_RUN_LOG
    result = {
        "total_cycles": 0,
        "total_signals": 0,
        "total_trades": 0,
        "total_exits": 0,
        "avg_duration_s": 0.0,
        "final_bankroll": 0.0,
        "start_time": None,
        "end_time": None,
    }
    try:
        if not Path(path).exists():
            return result
        entries = []
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if line:
                try:
                    entries.append(_json.loads(line))
                except _json.JSONDecodeError:
                    pass
        if not entries:
            return result
        result["total_cycles"] = len(entries)
        result["total_signals"] = sum(e.get("signals_generated", 0) for e in entries)
        result["total_trades"] = sum(e.get("executed", 0) for e in entries)
        result["total_exits"] = sum(e.get("exits", 0) for e in entries)
        durations = [e.get("duration_s", 0) for e in entries if e.get("duration_s") is not None]
        result["avg_duration_s"] = sum(durations) / len(durations) if durations else 0.0
        result["final_bankroll"] = entries[-1].get("bankroll", 0.0)
        result["start_time"] = entries[0].get("timestamp")
        result["end_time"] = entries[-1].get("timestamp")
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)
    return result


def _write_cycle_metrics(conn, summary: dict, cycle_number: int) -> None:
    """Write cycle metrics to cycle_history table and health.json. Best-effort — never raises."""
    import json as _json
    from shared.portfolio import compute_portfolio_value

    try:
        now_iso = datetime.now(timezone.utc).isoformat()

        # Read current portfolio state
        try:
            port_row = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()
            current_bankroll = float(port_row["bankroll"]) if port_row else 0.0
        except Exception:
            current_bankroll = 0.0

        try:
            open_positions = _load_open_positions(conn)
            open_pos_count = len(open_positions)
            portfolio_value = compute_portfolio_value(current_bankroll, open_positions)
        except Exception:
            open_pos_count = 0
            portfolio_value = current_bankroll

        import json as _json_metrics
        _rejection_json = None
        _rej_counts = summary.get("rejection_counts")
        if _rej_counts:
            _rejection_json = _json_metrics.dumps(_rej_counts)

        conn.execute(
            """INSERT INTO cycle_history
               (timestamp, cycle_number, markets_fetched, forecasts_fetched,
                signals_total, signals_executable, trades_executed, exits_triggered,
                positions_open, bankroll, portfolio_value, errors_count,
                rejection_breakdown_json, cycle_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                now_iso,
                cycle_number,
                summary.get("markets_fetched", 0),
                summary.get("forecasts_fetched", 0),
                summary.get("signals_generated", 0),
                summary.get("signals_executable", 0),
                summary.get("executed", 0),
                summary.get("exits", 0),
                open_pos_count,
                current_bankroll,
                portfolio_value,
                0,  # errors_count
                _rejection_json,
                summary.get("cycle_id"),
            ),
        )
        conn.commit()
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    # Write health.json — preserve keys already written by write_heartbeat
    # (e.g. cycle_number, component_health, last_vacuum)
    try:
        hp = HEALTH_PATH
        existing: dict = {}
        if hp.exists():
            try:
                existing = _json.loads(hp.read_text())
            except Exception as _exc:
                import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)
        # Monotonic cycle_number: take the max of what brain already wrote vs the passed value
        preserved_cycle = max(int(existing.get("cycle_number", 0)), cycle_number)
        health = {
            **existing,   # preserve component_health, last_vacuum, etc.
            "status": "healthy",
            "pid": os.getpid(),
            "last_cycle_at": datetime.now(timezone.utc).isoformat(),
            "cycle_number": preserved_cycle,
            "positions_open": open_pos_count,
            "bankroll": current_bankroll,
            "portfolio_value": portfolio_value,
            "errors_count": 0,
        }
        DATA_DIR.mkdir(exist_ok=True)
        hp.write_text(_json.dumps(health, indent=2))
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)


def _check_cycle_health(
    summary: dict,
    current_bankroll: float,
    peak_bankroll: float,
    zero_signal_cycles: int,
) -> None:
    """Log anomaly warnings after each cycle in autoloop."""
    markets = summary.get("markets_fetched", 0)
    forecasts = summary.get("forecasts_fetched", 0)

    if markets == 0:
        print("[health] WARNING: markets_fetched == 0 this cycle", file=sys.stderr)
    if forecasts == 0 and markets > 0:
        print("[health] WARNING: forecasts_fetched == 0 despite markets being available",
              file=sys.stderr)
    if zero_signal_cycles >= 50:
        print(
            f"[health] WARNING: {zero_signal_cycles} consecutive zero-executable-signal cycles",
            file=sys.stderr,
        )
    if peak_bankroll > 0 and current_bankroll < 0.80 * peak_bankroll:
        drawdown_pct = (1.0 - current_bankroll / peak_bankroll) * 100
        print(
            f"[health] WARNING: Bankroll ${current_bankroll:.0f} is {drawdown_pct:.1f}% below "
            f"peak ${peak_bankroll:.0f} (>20% drawdown)",
            file=sys.stderr,
        )


def _maybe_run_autoresearch(conn) -> None:
    """Run one autoresearch cycle if 5+ new settlements since last experiment.

    Optimization gate: requires ≥50 total settled positions before any
    autoresearch can run.  Fresh paper data is too thin to optimize on.
    """
    # Optimization safety gate — do not remove or lower this threshold
    n_settled = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE status IN ('WON','LOST') "
        "AND realized_pnl IS NOT NULL "
        "AND source_env = 'paper'"
    ).fetchone()[0]
    if n_settled < 50:
        return  # optimization locked until 50+ settled trades

    last_exp_time = conn.execute(
        "SELECT MAX(created_at) FROM experiments"
    ).fetchone()[0] or "2000-01-01T00:00:00+00:00"

    n_new = conn.execute(
        "SELECT COUNT(*) FROM settlement_cache WHERE fetched_at > ?",
        (last_exp_time,)
    ).fetchone()[0]

    if n_new >= 5:
        print(f"[main] {n_new} new settlements since last experiment — running autoresearch")
        run_autoresearch()


def _load_open_positions(conn) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM positions
           WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE',
                                'EXITED_STOP','EXITED_PRE_SETTLEMENT')"""
    ).fetchall()
    return [dict(r) for r in rows]


def _post_last_cycle(summary: dict, port: int = 5001) -> None:
    """Push last-cycle summary to dashboard API (best-effort)."""
    try:
        import urllib.request, json as _json
        data = _json.dumps(summary).encode()
        req = urllib.request.Request(
            f"http://localhost:{port}/api/last_cycle",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=1)
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)


def _check_kill_switch(conn, paper: bool = False) -> str | None:
    """
    Check daily loss and trade limits before each cycle.
    Returns a kill reason string if the loop should stop, else None.
    In paper mode, trade count limit is skipped (paper needs unlimited trades for data).
    """
    from datetime import date
    today = date.today().isoformat()

    daily_pnl = conn.execute(
        """SELECT COALESCE(SUM(realized_pnl), 0)
           FROM positions
           WHERE DATE(closed_at) = ? AND realized_pnl IS NOT NULL""",
        (today,)
    ).fetchone()[0]
    loss_limit = float(os.environ.get("DAILY_LOSS_LIMIT", "5000"))
    if daily_pnl < -loss_limit:
        return f"[KILL SWITCH] Daily loss limit hit (realized PnL today = ${daily_pnl:.2f})"

    # Daily trade count — skip in paper mode (paper needs unlimited trades for data)
    if not paper:
        daily_trades = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE DATE(opened_at) = ?",
            (today,)
        ).fetchone()[0]
        if daily_trades > 30:
            return f"[KILL SWITCH] Max daily trades hit ({daily_trades} trades today)"

    return None


def autoloop(interval_seconds: int | None = None, paper: bool = True, live: bool = False) -> None:
    interval_seconds = interval_seconds or int(os.environ.get("POLL_INTERVAL_S", 300))
    mode = "live" if live else "paper"
    _acquire_pid_lock()
    _print_config()
    print(f"[main] Starting autoloop (interval={interval_seconds}s, mode={mode})")
    if not live:
        print(
            "\n[main] Paper trading milestones:\n"
            "  AFTER 24H:\n"
            "    python3 scripts/daily_paper_check.py\n"
            "    python3 scripts/validate_settlements.py\n"
            "    python3 main.py --paper --city-stats\n"
            "\n"
            "  AFTER 48H:\n"
            "    python3 scripts/daily_paper_check.py\n"
            "    python3 scripts/validate_settlements.py\n"
            "    python3 main.py --paper --positions | head -20\n"
            "\n"
            "  AFTER 1 WEEK:\n"
            "    python3 scripts/money_truth_audit.py --db data/paper_bot.db\n"
        )
    def _seed_cycle_number(conn, run_type: str = "paper") -> int:
        """Best-effort monotonic seed from the runtime heartbeat + paper ledger."""
        health_cycle = 0
        ledger_cycle = 0
        try:
            import json
            hp = HEALTH_PATH
            if hp.exists():
                d = json.loads(hp.read_text())
                health_cycle = int(d.get("cycle_number", 0) or 0)
        except Exception:
            pass
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(cycle_number), 0) FROM cycle_ledger WHERE run_type=?",
                (run_type,),
            ).fetchone()
            ledger_cycle = int(row[0] or 0)
        except Exception:
            pass
        print(f"[main] cycle seed sources: health={health_cycle}, ledger={ledger_cycle}")
        return max(health_cycle, ledger_cycle)

    # Single persistent connection for kill switch checks — reused each cycle
    _loop_conn = init_db(PAPER_DB_PATH if (paper and not live) else None)
    _run_type = "paper" if paper and not live else ("live" if live else "manual")
    cycle_n = _seed_cycle_number(_loop_conn, _run_type)
    print(f"[main] Seeded cycle_n={cycle_n} for run_type={_run_type}")
    consecutive_errors = 0
    peak_bankroll = 0.0
    zero_signal_cycles = 0
    while True:
        # Kill switch: check before each cycle using persistent connection
        kill_reason = _check_kill_switch(_loop_conn, paper=paper)
        if kill_reason:
            print(kill_reason)
            sys.exit(1)

        # Circuit breaker: pause execution after 5 consecutive errors
        if consecutive_errors >= 5:
            print(
                f"[main] CIRCUIT BREAKER: {consecutive_errors} consecutive errors — "
                f"pausing execution this cycle",
                file=sys.stderr,
            )
            time.sleep(interval_seconds)
            continue

        cycle_n += 1
        t0 = time.time()
        try:
            # Auto-recovery for known transient failure modes
            try:
                summary = run_once(paper=paper, live=live, cycle_number=cycle_n, conn=_loop_conn)
            except sqlite3.OperationalError as db_exc:
                if "database is locked" in str(db_exc).lower():
                    print(f"[main] DB locked — waiting 10s and retrying once", file=sys.stderr)
                    time.sleep(10)
                    summary = run_once(paper=paper, live=live, cycle_number=cycle_n, conn=_loop_conn)
                else:
                    raise
            except requests.exceptions.Timeout as timeout_exc:
                print(f"[main] Request timeout — skipping cycle: {timeout_exc}", file=sys.stderr)
                time.sleep(interval_seconds)
                continue
            except requests.exceptions.ConnectionError as conn_exc:
                print(f"[main] Connection error — waiting 30s: {conn_exc}", file=sys.stderr)
                time.sleep(30)
                time.sleep(interval_seconds)
                continue
            consecutive_errors = 0  # reset on success
            elapsed = time.time() - t0
            m, s = divmod(int(elapsed), 60)
            elapsed_str = f"{m}m{s:02d}s" if m else f"{s}s"

            # Read bankroll and open position count from summary (populated by run_once)
            current_bankroll = summary.get("bankroll", 0.0)
            bankroll_str = f"${current_bankroll:.0f}" if current_bankroll else "n/a"
            if current_bankroll > peak_bankroll:
                peak_bankroll = current_bankroll
            positions_str = str(summary.get("open_positions_count", "?"))

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(
                f"[{now_str}] cycle #{cycle_n}: "
                f"markets={summary.get('markets_fetched', '?')} "
                f"forecasts={summary.get('forecasts_fetched', '?')} "
                f"signals={summary['signals_generated']} "
                f"exec={summary['executed']} "
                f"exits={summary['exits']} "
                f"positions={positions_str} "
                f"bankroll={bankroll_str} | {elapsed_str}"
            )
            _post_last_cycle(summary)

            # Anomaly detection
            _check_cycle_health(summary, current_bankroll, peak_bankroll, zero_signal_cycles)
            if summary.get("signals_generated", 0) == 0:
                zero_signal_cycles += 1
            else:
                zero_signal_cycles = 0

        except KeyboardInterrupt:
            _print_paper_run_summary()
            return
        except Exception as exc:
            elapsed = time.time() - t0
            consecutive_errors += 1
            print(f"[main] cycle #{cycle_n} error ({elapsed:.1f}s): {exc}", file=sys.stderr)
        time.sleep(interval_seconds)


def _print_paper_run_summary() -> None:
    """Print aggregate stats from the paper run log to stdout."""
    summary = _generate_run_summary()
    print(
        f"\n[main] Run summary: "
        f"{summary['total_cycles']} cycles, "
        f"{summary['total_signals']} signals, "
        f"{summary['total_trades']} trades, "
        f"{summary['total_exits']} exits, "
        f"final bankroll=${summary['final_bankroll']:.2f}, "
        f"avg cycle {summary['avg_duration_s']:.1f}s"
    )


def run_calibrate() -> None:
    """Run the calibration pipeline."""
    from dataclasses import replace
    from research.calibrator import run_calibration
    conn = init_db()
    result = run_calibration(conn, PARAMS)
    # Apply optimised values to a copy — never mutate the global singleton here
    if result.new_params:
        calibrated = replace(
            PARAMS,
            base_std_f=result.new_params.get("base_std_f", PARAMS.base_std_f),
            temp_scaling_T=result.new_params.get("temp_T", PARAMS.temp_scaling_T),
        )
        print(f"[calibrate] done: {result}")
        print(f"[calibrate] calibrated params: base_std_f={calibrated.base_std_f:.2f} "
              f"temp_T={calibrated.temp_scaling_T:.3f}")
    else:
        print(f"[calibrate] done: {result}")


def run_autoresearch() -> None:
    """Propose and run one autoresearch experiment cycle."""
    from research.autoresearch import ExperimentRegistry
    from research.calibrator import _load_resolved_predictions, _build_trade_log
    conn = init_db()
    rows = _load_resolved_predictions(conn)
    trade_log = _build_trade_log(rows)
    if len(trade_log) < 6:
        print(f"[autoresearch] Not enough resolved trades ({len(trade_log)}) to run experiments.")
        return
    registry = ExperimentRegistry(conn, PARAMS)
    result = registry.run_cycle(trade_log)
    print(
        f"[autoresearch] experiment={result['experiment_id']} "
        f"baseline={result['baseline_brier']:.4f} "
        f"candidate={result['candidate_brier']:.4f} "
        f"improvement={result['improvement_pct']:.1f}% "
        f"promoted={result['promoted']}"
    )


def run_cleanup(paper: bool = False) -> None:
    """Clean zombie positions and DB inconsistencies."""
    conn = init_db(PAPER_DB_PATH if paper else None)
    now = datetime.now(timezone.utc).isoformat()

    # 1. Close zombie positions (size_usd <= 0)
    zombies = conn.execute(
        "SELECT id FROM positions WHERE size_usd <= 0 AND status NOT IN "
        "('WON','LOST','EXITED_STOP','EXITED_CONVERGENCE','EXITED_PRE_SETTLEMENT')"
    ).fetchall()
    for z in zombies:
        conn.execute(
            "UPDATE positions SET status='EXITED_STOP', exit_reason='zero_size_cleanup', "
            "realized_pnl=0, closed_at=? WHERE id=?",
            (now, z["id"])
        )

    # 2. Sync bankroll = cash_available
    conn.execute("UPDATE portfolio SET cash_available = bankroll WHERE id=1")

    conn.commit()
    db_label = "paper" if paper else "live"
    print(f"Cleaned {len(zombies)} zombie positions ({db_label} DB)")


def run_health() -> None:
    """Print bot health status: loop process, last cycle, positions, DB state."""
    import json as _json

    # Check data/health.json first (most accurate last-cycle information)
    health_path = HEALTH_PATH
    if health_path.exists():
        try:
            h = _json.loads(health_path.read_text())
            last_at = datetime.fromisoformat(h["last_cycle_at"])
            now_dt = datetime.now(timezone.utc)
            age_s = (now_dt - last_at).total_seconds()
            age_str = f"{age_s/60:.1f}m ago"

            status = h.get("status", "unknown").upper()
            warnings = []
            if age_s > 600:
                warnings.append(f"Last cycle {age_str} (>10min ago — may be stuck)")
            if h.get("errors_count", 0) > 0:
                warnings.append(f"Errors in last cycle: {h['errors_count']}")

            print(f"Bot Status: {status}")
            print(f"PID: {h.get('pid', 'unknown')}")
            print(f"Last cycle: {age_str} (cycle #{h.get('cycle_number', '?')})")
            print(f"Positions: {h.get('positions_open', '?')} open")
            print(f"Portfolio: ${h.get('portfolio_value', 0):,.2f}")
            for w in warnings:
                print(f"WARNING: {w}")
            print()
        except Exception as exc:
            print(f"[health.json parse error: {exc}]")

    pid_path = BOT_PID_PATH
    loop_pid_path = LOOP_PID_PATH

    # Check loop process
    for label, ppath in [("Paper loop", loop_pid_path), ("Bot lock", pid_path)]:
        if ppath.exists():
            try:
                pid = int(ppath.read_text().strip())
                try:
                    os.kill(pid, 0)
                    status = f"RUNNING (PID {pid})"
                except ProcessLookupError:
                    status = f"DEAD (stale PID {pid})"
            except (ValueError, OSError):
                status = "UNKNOWN (bad pid file)"
        else:
            status = "NOT RUNNING (no pid file)"
        print(f"{label}: {status}")

    # DB state — show both DBs when paper DB exists
    for _db_label, _db_path in [
        ("Live DB", DB_PATH),
        ("Paper DB", PAPER_DB_PATH),
    ]:
        if not _db_path.exists() and _db_label == "Paper DB":
            print(f"{_db_label}: not found ({_db_path})")
            continue
        try:
            conn = init_db(_db_path)
            journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
            timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            db_status = f"OK, journal={journal}, busy_timeout={timeout}ms — {_db_path}"
        except Exception as exc:
            db_status = f"ERROR: {exc}"
        print(f"{_db_label}: {db_status}")

    # Portfolio + positions
    try:
        row = conn.execute("SELECT bankroll, cash_available FROM portfolio WHERE id=1").fetchone()
        if row:
            print(f"Bankroll: ${float(row['bankroll']):.2f}")
        n_open = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status NOT IN "
            "('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"
        ).fetchone()[0]
        n_closed = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE realized_pnl IS NOT NULL"
        ).fetchone()[0]
        print(f"Positions: {n_open} open, {n_closed} closed")
    except Exception as exc:
        print(f"Positions: ERROR: {exc}")

    # Last cycle time (from most recent forecast fetch)
    try:
        last_fc = conn.execute(
            "SELECT MAX(fetched_at) FROM forecasts"
        ).fetchone()[0]
        if last_fc:
            from datetime import datetime as _dt
            try:
                last_dt = _dt.fromisoformat(last_fc.replace("Z", "+00:00"))
                now_dt = _dt.now(timezone.utc)
                delta = now_dt - last_dt.replace(tzinfo=timezone.utc) if last_dt.tzinfo is None else now_dt - last_dt
                mins = int(delta.total_seconds() / 60)
                print(f"Last forecast: {last_fc} ({mins} minutes ago)")
            except Exception:
                print(f"Last forecast: {last_fc}")
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    # Recent errors (last hour)
    try:
        _cutoff_1h = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        n_errors = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status='LOST' AND opened_at > ?",
            (_cutoff_1h,),
        ).fetchone()[0]
        print(f"Losses last hour: {n_errors}")
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)


def run_dashboard(port: int = 5001) -> None:
    """Start the dashboard API server."""
    try:
        from dashboard.api import run
        run(port=port)
    except ImportError:
        print("[dashboard] flask not installed. Run: pip install flask")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Weather Trading Bot")
    parser.add_argument("--paper", action="store_true",
                        help="Paper trade with real market data (default mode)")
    parser.add_argument("--live", action="store_true",
                        help="Execute real trades (requires API keys)")
    parser.add_argument("--loop", action="store_true",
                        help="Run in continuous loop")
    parser.add_argument("--interval", type=int, default=None,
                        help="Loop interval in seconds (default: POLL_INTERVAL_S from .env.dev or 300)")
    parser.add_argument("--calibrate", action="store_true",
                        help="Run calibration cycle and exit")
    parser.add_argument("--dashboard", action="store_true",
                        help="Start dashboard API server")
    parser.add_argument("--port", type=int, default=5001,
                        help="Dashboard port (default: 5001)")
    parser.add_argument("--autoresearch", action="store_true",
                        help="Run one autoresearch experiment cycle")
    parser.add_argument("--diagnose", action="store_true",
                        help="Test all APIs and DB connectivity")
    parser.add_argument("--status", action="store_true",
                        help="Show portfolio + open positions, no trading")
    parser.add_argument("--positions", action="store_true",
                        help="Show all open positions with unrealized PnL and recommendations")
    parser.add_argument("--city-stats", action="store_true",
                        help="Show per-city win rate and PnL, no trading")
    parser.add_argument("--strategy-stats", action="store_true",
                        help="Show per-strategy win rate, PnL, and open positions")
    parser.add_argument("--health", action="store_true",
                        help="Show bot health: loop status, DB, positions")
    parser.add_argument("--restart", action="store_true",
                        help="Kill existing instance before starting")
    parser.add_argument("--frontier-stats", action="store_true",
                        help="Show experiment frontier stats by gate")
    parser.add_argument("--atlas-update", action="store_true",
                        help="Update experiment context atlas and print summary")
    parser.add_argument("--tape-summary", action="store_true",
                        help="Show experiment state tape edge decay curves")
    parser.add_argument("--policy-report", action="store_true",
                        help="Discover and print experiment policy candidates")
    parser.add_argument("--shadow-status", action="store_true",
                        help="Show shadow league book standings")
    parser.add_argument("--shadow-revert", nargs=2, metavar=("ID", "REASON"),
                        help="Emergency revert a shadow league promotion by ledger ID")
    parser.add_argument("--cleanup", action="store_true",
                        help="Clean zombie positions and DB inconsistencies")
    args = parser.parse_args()

    if args.restart:
        _handle_restart()

    if args.frontier_stats:
        try:
            from experiments.storage import init_experiment_db, EXPERIMENT_DB_PATH
            from experiments.frontier import compute_frontier_stats
            conn = init_experiment_db(EXPERIMENT_DB_PATH)
            stats = compute_frontier_stats(conn)
            if not stats:
                print("No settled decisions yet.")
            else:
                for gate, s in stats.items():
                    print(f"{gate}: false_reject={s['false_reject_rate']:.0%} "
                          f"sample={s['sample_size']}")
        except Exception as exc:
            print(f"frontier-stats error: {exc}")
    elif args.atlas_update:
        try:
            from experiments.storage import init_experiment_db, EXPERIMENT_DB_PATH
            from experiments.atlas import update_atlas
            conn = init_experiment_db(EXPERIMENT_DB_PATH)
            written = update_atlas(conn)
            print(f"Atlas updated: {written} rows written")
        except Exception as exc:
            print(f"atlas-update error: {exc}")
    elif args.tape_summary:
        try:
            from experiments.storage import init_experiment_db, EXPERIMENT_DB_PATH
            from experiments.tape import compute_edge_decay_curves, init_tape_tables
            conn = init_experiment_db(EXPERIMENT_DB_PATH)
            init_tape_tables(conn)
            curves = compute_edge_decay_curves(conn)
            if not curves:
                print("No tape data yet.")
            else:
                for bucket, means in curves.items():
                    print(f"{bucket}: mean_edge={means[0]:.4f}")
        except Exception as exc:
            print(f"tape-summary error: {exc}")
    elif args.policy_report:
        try:
            from experiments.storage import init_experiment_db, EXPERIMENT_DB_PATH
            from experiments.compiler import discover_candidates, compile_report
            conn = init_experiment_db(EXPERIMENT_DB_PATH)
            discover_candidates(conn)
            print(compile_report(conn))
        except Exception as exc:
            print(f"policy-report error: {exc}")
    elif args.shadow_status:
        try:
            from experiments.storage import init_experiment_db, EXPERIMENT_DB_PATH
            from experiments.shadow import init_shadow_tables
            from scripts.experiment_worker import print_status
            conn = init_experiment_db(EXPERIMENT_DB_PATH)
            init_shadow_tables(conn)
            print_status(conn)
        except Exception as exc:
            print(f"shadow-status error: {exc}")
    elif args.shadow_revert:
        try:
            from experiments.storage import init_experiment_db, EXPERIMENT_DB_PATH
            from experiments.shadow import init_shadow_tables, emergency_revert
            conn = init_experiment_db(EXPERIMENT_DB_PATH)
            init_shadow_tables(conn)
            ledger_id, reason = args.shadow_revert
            emergency_revert(conn, ledger_id, reason)
            print(f"[main] Emergency revert {ledger_id}: {reason}")
        except Exception as exc:
            print(f"shadow-revert error: {exc}")
    elif args.cleanup:
        run_cleanup(paper=args.paper)
    elif args.health:
        run_health()
    elif args.strategy_stats:
        run_strategy_stats()
    elif args.dashboard:
        run_dashboard(port=args.port)
    elif args.diagnose:
        run_diagnose()
    elif args.city_stats:
        run_city_stats()
    elif args.status:
        run_status(paper=args.paper)
    elif args.positions:
        run_positions_detail(paper=args.paper)
    elif args.autoresearch:
        run_autoresearch()
    elif args.calibrate:
        run_calibrate()
    elif args.loop:
        autoloop(
            interval_seconds=args.interval,
            paper=args.paper or not args.live,
            live=args.live,
        )
    else:
        _print_config()
        result = run_once(paper=args.paper or not args.live, live=args.live)
        print(result)
