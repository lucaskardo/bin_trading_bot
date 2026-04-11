#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
ENV_FILE = REPO_ROOT / ".env.dev"
LOCK_PATH = DATA_DIR / "polymarket_public_capture.lock"
EXPERIMENT_DB_PATH = DATA_DIR / "experiment_platform.db"
HEALTH_PATH = DATA_DIR / "health.json"
SOURCE_ENV = "public_capture"
CAPTURE_SCOPE = "full_market_observation"
CAPTURE_REGIME = "capture_only"
PUBLIC_CAPTURE_CORPUS_RULE = {
    "preferred_source_env": SOURCE_ENV,
    "exclude_markets_json": ["[]"],
    "legacy_fallback": {
        "capture_scope": CAPTURE_SCOPE,
        "cycle_number_gte": 999011,
        "markets_json_must_not_equal": "[]",
    },
}

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from clients.polymarket_client import fetch_all_weather_markets
from core.provenance import code_version, params_hash
from experiments.storage import init_experiment_db
from experiments.types import FrontierSnapshot, _dumps
from runtime.repo_env import load_repo_env
from shared.params import PARAMS


class PublicCaptureBlockedError(RuntimeError):
    """Raised when capture-only collection cannot produce a clean snapshot."""


def _read_health_cycle() -> int:
    try:
        if not HEALTH_PATH.exists():
            return 0
        payload = json.loads(HEALTH_PATH.read_text())
        return int(payload.get("cycle_number", 0) or 0)
    except Exception:
        return 0


def _read_snapshot_cycle(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(cycle_number), 0) "
        "FROM experiment_snapshots "
        "WHERE capture_scope=?",
        (CAPTURE_SCOPE,),
    ).fetchone()
    return int(row[0] or 0)


def _next_cycle_number(conn: sqlite3.Connection) -> int:
    return max(_read_health_cycle(), _read_snapshot_cycle(conn)) + 1


def _snapshot_count(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM experiment_snapshots WHERE capture_scope=?",
        (CAPTURE_SCOPE,),
    ).fetchone()
    return int(row[0] or 0)


def _latest_snapshot(conn: sqlite3.Connection) -> dict | None:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT snapshot_id, cycle_number, source_env, created_at "
        "FROM experiment_snapshots "
        "WHERE capture_scope=? "
        "ORDER BY datetime(created_at) DESC, cycle_number DESC "
        "LIMIT 1",
        (CAPTURE_SCOPE,),
    ).fetchone()
    return dict(row) if row else None


def _build_snapshot(cycle_number: int, markets: list[dict]) -> FrontierSnapshot:
    params_dict = asdict(PARAMS)
    markets_json = _dumps(markets)
    content_hash = hashlib.sha256(
        _dumps(
            {
                "source_env": SOURCE_ENV,
                "capture_scope": CAPTURE_SCOPE,
                "markets": markets,
                "params_hash": params_hash(PARAMS),
            }
        ).encode()
    ).hexdigest()
    now = datetime.now(timezone.utc).isoformat()
    return FrontierSnapshot(
        snapshot_id=os.urandom(8).hex(),
        cycle_number=cycle_number,
        source_env=SOURCE_ENV,
        code_version=code_version(),
        params_hash=params_hash(PARAMS),
        params_snapshot=params_dict,
        markets_json=markets_json,
        forecasts_summary_json=_dumps([]),
        signals=[],
        official_orders=[],
        allocations={},
        open_positions=[],
        bankroll=0.0,
        component_health={"capture_path": CAPTURE_REGIME},
        degradation_multiplier=1.0,
        regime=CAPTURE_REGIME,
        capture_scope=CAPTURE_SCOPE,
        created_at=now,
        content_hash=content_hash,
    )


def capture_public_snapshot(exp_conn: sqlite3.Connection, cycle_number: int) -> dict:
    markets = fetch_all_weather_markets()
    if not markets:
        raise PublicCaptureBlockedError(
            "blocked_no_markets_fetched: refusing to insert empty public_capture snapshot"
        )
    snapshot = _build_snapshot(cycle_number, markets)
    before_count = _snapshot_count(exp_conn)
    before_latest = _latest_snapshot(exp_conn)
    exp_conn.execute(
        """INSERT OR IGNORE INTO experiment_snapshots
           (snapshot_id, cycle_number, source_env, code_version, params_hash,
            params_json, markets_json, forecasts_summary_json, signals_json,
            official_orders_json, allocations_json, open_positions_json, bankroll,
            component_health_json, degradation_multiplier, regime, capture_scope,
            content_hash, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            snapshot.snapshot_id,
            snapshot.cycle_number,
            snapshot.source_env,
            snapshot.code_version,
            snapshot.params_hash,
            _dumps(snapshot.params_snapshot),
            snapshot.markets_json,
            snapshot.forecasts_summary_json,
            _dumps(snapshot.signals),
            _dumps(snapshot.official_orders),
            _dumps(snapshot.allocations),
            _dumps(snapshot.open_positions),
            snapshot.bankroll,
            _dumps(snapshot.component_health),
            snapshot.degradation_multiplier,
            snapshot.regime,
            snapshot.capture_scope,
            snapshot.content_hash,
            snapshot.created_at,
        ),
    )
    exp_conn.commit()
    after_count = _snapshot_count(exp_conn)
    after_latest = _latest_snapshot(exp_conn)
    return {
        "status": "captured" if after_count > before_count else "deduped_no_new_snapshot",
        "cycle_number": cycle_number,
        "source_env": SOURCE_ENV,
        "before_full_market_observation_rows": before_count,
        "after_full_market_observation_rows": after_count,
        "row_delta": after_count - before_count,
        "before_latest_snapshot": before_latest,
        "after_latest_snapshot": after_latest,
        "summary": {
            "markets_fetched": len(markets),
            "forecasts_fetched": 0,
            "signals_generated": 0,
            "signals_executable": 0,
            "executed": 0,
            "exits": 0,
            "orders": [],
            "open_positions_count": 0,
        },
    }


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("WEATHER_BOT_ENV_FILE", str(ENV_FILE))
    load_repo_env(os.environ["WEATHER_BOT_ENV_FILE"])

    with LOCK_PATH.open("a+") as lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(json.dumps({"status": "skipped", "reason": "lock_held"}))
            return 0

        exp_conn = init_experiment_db(EXPERIMENT_DB_PATH)
        try:
            cycle_number = _next_cycle_number(exp_conn)
            payload = capture_public_snapshot(exp_conn, cycle_number)
            payload["env_file"] = os.environ["WEATHER_BOT_ENV_FILE"]
            payload["experiment_db_path"] = str(EXPERIMENT_DB_PATH)
            payload["paper_db_path"] = None
            print(json.dumps(payload, sort_keys=True, default=str))
            return 0
        except PublicCaptureBlockedError as exc:
            payload = {
                "status": "blocked",
                "env_file": os.environ["WEATHER_BOT_ENV_FILE"],
                "experiment_db_path": str(EXPERIMENT_DB_PATH),
                "paper_db_path": None,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
            print(json.dumps(payload, sort_keys=True))
            return 1
        except Exception as exc:
            payload = {
                "status": "error",
                "env_file": os.environ["WEATHER_BOT_ENV_FILE"],
                "experiment_db_path": str(EXPERIMENT_DB_PATH),
                "paper_db_path": None,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
            print(json.dumps(payload, sort_keys=True))
            return 1
        finally:
            exp_conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
