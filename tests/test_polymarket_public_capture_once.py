from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def _load_script_module():
    path = Path("scripts/polymarket_public_capture_once.py")
    spec = importlib.util.spec_from_file_location("polymarket_public_capture_once", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_capture_public_snapshot_writes_capture_only_snapshot(monkeypatch, tmp_path):
    module = _load_script_module()
    exp_path = tmp_path / "experiment_platform.db"
    exp_conn = module.init_experiment_db(exp_path)

    monkeypatch.setattr(
        module,
        "fetch_all_weather_markets",
        lambda: [
            {
                "id": "pm-1",
                "ticker": "pm-1",
                "city": "NYC",
                "target_date": "2099-01-01",
                "market_type": "above",
                "high_f": 75.0,
                "low_f": None,
                "market_price": 0.42,
                "exchange": "polymarket",
                "volume": 100.0,
                "open_interest": 200.0,
                "yes_token_id": "yes-1",
                "no_token_id": "no-1",
            }
        ],
    )

    payload = module.capture_public_snapshot(exp_conn, cycle_number=2001)

    row = exp_conn.execute(
        "SELECT cycle_number, source_env, capture_scope, signals_json, official_orders_json, "
        "open_positions_json, markets_json "
        "FROM experiment_snapshots"
    ).fetchone()

    assert payload["status"] == "captured"
    assert payload["summary"]["markets_fetched"] == 1
    assert row[0] == 2001
    assert row[1] == "public_capture"
    assert row[2] == "full_market_observation"
    assert json.loads(row[3]) == []
    assert json.loads(row[4]) == []
    assert json.loads(row[5]) == []
    assert json.loads(row[6])[0]["exchange"] == "polymarket"


def test_public_capture_corpus_rule_defaults():
    module = _load_script_module()

    assert module.PUBLIC_CAPTURE_CORPUS_RULE == {
        "preferred_source_env": "public_capture",
        "exclude_markets_json": ["[]"],
        "legacy_fallback": {
            "capture_scope": "full_market_observation",
            "cycle_number_gte": 999011,
            "markets_json_must_not_equal": "[]",
        },
    }


def test_capture_public_snapshot_with_zero_markets_fails_closed(monkeypatch, tmp_path):
    module = _load_script_module()
    exp_path = tmp_path / "experiment_platform.db"
    exp_conn = module.init_experiment_db(exp_path)

    monkeypatch.setattr(module, "fetch_all_weather_markets", lambda: [])

    try:
        module.capture_public_snapshot(exp_conn, cycle_number=2002)
    except module.PublicCaptureBlockedError as exc:
        assert "blocked_no_markets_fetched" in str(exc)
    else:
        raise AssertionError("Expected PublicCaptureBlockedError for zero fetched markets")

    row_count = exp_conn.execute("SELECT COUNT(*) FROM experiment_snapshots").fetchone()[0]
    assert row_count == 0
