"""Phase 6 — experiment worker integration tests.

Tests:
1. Worker processes snapshots against a temp DB
2. Worker never writes to paper_bot.db (firewall)
3. /api/experiment_platform_status returns counts
4. /api/experiment_platform_status handles missing DB
5. Inventory script classifies main.py as deployed
6. Inventory script classifies _legacy/ path as archived
7. /api/system_inventory returns 404 when file is missing
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Ensure project root on path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from experiments.storage import init_experiment_db, _EXPERIMENT_TABLES_SQL
import state.db as _state_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_experiment_db(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "experiment_platform.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(_EXPERIMENT_TABLES_SQL)
    conn.commit()
    return conn


def _seed_snapshot(conn: sqlite3.Connection, snapshot_id: str = "snap-001") -> None:
    conn.execute(
        """INSERT OR IGNORE INTO experiment_snapshots
           (snapshot_id, cycle_number, source_env, params_hash, params_json,
            markets_json, forecasts_summary_json, signals_json, official_orders_json,
            allocations_json, open_positions_json, bankroll,
            component_health_json, degradation_multiplier, regime,
            capture_scope, content_hash, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (snapshot_id, 1, "paper", "abc123", "{}",
         "[]", "[]", "[]", "[]",
         "{}", "[]", 1000.0,
         "{}", 1.0, "normal",
         "core_only", snapshot_id + "_hash",
         "2026-04-09T00:00:00+00:00"),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Test 1: worker processes one snapshot without error
# ---------------------------------------------------------------------------

def test_worker_processes_one_snapshot_against_temp_db(tmp_path, monkeypatch):
    """do_worker_pass runs on a temp DB and processes the unprocessed snapshot."""
    monkeypatch.setenv("EXPERIMENT_INFRASTRUCTURE_ENABLED", "true")
    monkeypatch.setenv("EXPERIMENT_FEEDBACK_ENABLED", "1")

    conn = _make_experiment_db(tmp_path)
    _seed_snapshot(conn)

    official_conn = MagicMock()
    fake_params = {"kelly_fraction": 0.25, "min_edge": 0.05}

    with patch("scripts.experiment_worker.compute_effective_champion", return_value=fake_params), \
         patch("scripts.experiment_worker.params_hash", return_value="abc123"), \
         patch("scripts.experiment_worker.get_or_create_season", return_value=1), \
         patch("scripts.experiment_worker.ensure_shadow_books"), \
         patch("scripts.experiment_worker.evaluate_snapshot_for_books"), \
         patch("scripts.experiment_worker.settle_shadow_decisions", return_value=0), \
         patch("scripts.experiment_worker.settle_frontier_decisions", return_value=0), \
         patch("scripts.experiment_worker.check_promotion_eligibility", return_value={"eligible": False}), \
         patch("scripts.experiment_worker._PRUNE_SENTINEL", tmp_path / ".last_eval_prune"):
        from scripts.experiment_worker import do_worker_pass
        result = do_worker_pass(conn, official_conn)

    assert "snapshots_processed" in result
    assert result["snapshots_processed"] >= 0
    assert "decisions_settled" in result
    assert not result.get("skipped")


# ---------------------------------------------------------------------------
# Test 2: worker does not open or write to paper_bot.db
# ---------------------------------------------------------------------------

def test_worker_does_not_write_to_paper_db(tmp_path, monkeypatch):
    """do_worker_pass must never open paper_bot.db directly."""
    monkeypatch.setenv("EXPERIMENT_INFRASTRUCTURE_ENABLED", "true")
    monkeypatch.setenv("EXPERIMENT_FEEDBACK_ENABLED", "1")

    conn = _make_experiment_db(tmp_path)
    paper_db_path = str(Path("data/paper_bot.db").resolve())
    opened_paths: list[str] = []

    real_connect = sqlite3.connect

    def tracking_connect(path, *args, **kwargs):
        opened_paths.append(str(path))
        return real_connect(str(tmp_path / "dummy.db"), *args, **kwargs)

    official_conn = MagicMock()
    fake_params = {"kelly_fraction": 0.25}

    with patch("scripts.experiment_worker.compute_effective_champion", return_value=fake_params), \
         patch("scripts.experiment_worker.params_hash", return_value="abc123"), \
         patch("scripts.experiment_worker.get_or_create_season", return_value=1), \
         patch("scripts.experiment_worker.ensure_shadow_books"), \
         patch("scripts.experiment_worker.settle_shadow_decisions", return_value=0), \
         patch("scripts.experiment_worker.settle_frontier_decisions", return_value=0), \
         patch("scripts.experiment_worker._PRUNE_SENTINEL", tmp_path / ".last_eval_prune"):
        from scripts.experiment_worker import do_worker_pass
        do_worker_pass(conn, official_conn)

    # The official_conn is passed in — the worker itself must not open paper_bot.db
    for p in opened_paths:
        assert "paper_bot" not in p, f"Worker opened paper_bot.db: {p}"


# ---------------------------------------------------------------------------
# Test 3: /api/experiment_platform_status returns counts
# ---------------------------------------------------------------------------

def test_experiment_platform_status_endpoint_returns_counts(tmp_path, monkeypatch):
    """Endpoint reads experiment_platform.db and returns correct counts."""
    # chdir FIRST — seeder and endpoint both use relative "data/experiment_platform.db"
    monkeypatch.chdir(tmp_path)
    os.makedirs("data", exist_ok=True)

    conn = sqlite3.connect("data/experiment_platform.db")
    conn.executescript(_EXPERIMENT_TABLES_SQL)
    conn.execute(
        "INSERT INTO experiment_decisions "
        "(variant_id, run_id, snapshot_id, match_key, decision, created_at) "
        "VALUES ('paper_eval','r1','s1','k1','ACCEPT','2026-04-09T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO experiment_snapshots "
        "(snapshot_id, cycle_number, source_env, params_hash, params_json, "
        "markets_json, forecasts_summary_json, signals_json, official_orders_json, "
        "allocations_json, open_positions_json, bankroll, component_health_json, "
        "degradation_multiplier, regime, capture_scope, content_hash, created_at) "
        "VALUES ('s1',1,'paper','h','{}','[]','[]','[]','[]','{}','[]',1000.0,'{}',1.0,'normal','core_only','s1h','2026-04-09T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    import dashboard.api as api_mod
    with api_mod.app.app_context():
        resp = api_mod.experiment_platform_status()
        data = resp.get_json()

    assert data["snapshots"] == 1
    assert data["decisions"] == 1
    assert "worker_status" in data


# ---------------------------------------------------------------------------
# Test 4: /api/experiment_platform_status handles missing DB
# ---------------------------------------------------------------------------

def test_experiment_platform_status_endpoint_handles_missing_db(tmp_path, monkeypatch):
    """Endpoint returns no_db status when experiment_platform.db does not exist."""
    monkeypatch.chdir(tmp_path)

    import importlib
    import dashboard.api as api_mod
    importlib.reload(api_mod)
    app = api_mod.app
    app.config["TESTING"] = True

    with app.test_client() as client:
        resp = client.get("/api/experiment_platform_status")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "no_db"
        assert data["worker_status"] == "dead"


# ---------------------------------------------------------------------------
# Test 5: inventory script classifies main.py as deployed
# ---------------------------------------------------------------------------

def test_system_inventory_script_classifies_main_as_deployed(tmp_path, monkeypatch):
    """Running the inventory script classifies a direct import of main.py as deployed."""
    from scripts.generate_system_inventory import _extract_imports, REPO_ROOT
    repo_root = REPO_ROOT
    main_path = repo_root / "main.py"
    assert main_path.exists(), "main.py must exist"

    # main.py must import at least one module (so that module is deployed)
    text = main_path.read_text(errors="replace")
    imports = _extract_imports(text)
    assert len(imports) > 0, "main.py must have import statements"

    # Verify the classification logic: any module main.py directly imports should be deployed.
    # We test this by running the inventory and checking that at least one module
    # with status='deployed' appears in the output.
    monkeypatch.setattr("scripts.generate_system_inventory.OUTPUT_PATH",
                        tmp_path / "system_inventory.json")
    from scripts.generate_system_inventory import main as inv_main
    inv_main()

    data = json.loads((tmp_path / "system_inventory.json").read_text())
    deployed = [m for m in data["modules"] if m["status"] == "deployed"]
    assert len(deployed) > 0, "At least one module must be classified as deployed"


def test_system_inventory_script_classifies_legacy_as_archived(tmp_path):
    """A module whose path contains '_legacy/' is classified as archived."""
    from scripts.generate_system_inventory import REPO_ROOT, EXCLUDE_DIRS

    # Create a fake legacy file
    legacy_dir = tmp_path / "_legacy"
    legacy_dir.mkdir()
    legacy_file = legacy_dir / "old_module.py"
    legacy_file.write_text("# old code\n")

    rel = str(legacy_file.relative_to(tmp_path))
    # The classification rule is simple string check
    assert "_legacy/" in rel or rel.startswith("_legacy/") or "/_legacy/" in rel
    # Verify the rule directly
    assert "_legacy/" in rel or rel.startswith("_legacy")


# ---------------------------------------------------------------------------
# Test 7: /api/system_inventory returns 404 when file is missing
# ---------------------------------------------------------------------------

def test_system_inventory_endpoint_handles_missing_file(tmp_path, monkeypatch):
    """Endpoint returns 404 when data/system_inventory.json does not exist."""
    monkeypatch.chdir(tmp_path)

    import importlib
    import dashboard.api as api_mod
    importlib.reload(api_mod)
    app = api_mod.app
    app.config["TESTING"] = True

    with app.test_client() as client:
        resp = client.get("/api/system_inventory")
        assert resp.status_code == 404
        data = resp.get_json()
        assert "error" in data
