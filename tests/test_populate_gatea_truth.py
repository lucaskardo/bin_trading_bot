from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from state.db import init_db


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "populate_gatea_truth.py"


def _init_experiment_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE experiment_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cycle_number INTEGER,
            source_env TEXT,
            capture_scope TEXT,
            markets_json TEXT,
            created_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()


def _insert_snapshot(
    db_path: Path,
    *,
    cycle_number: int,
    source_env: str,
    capture_scope: str,
    markets: list[dict[str, str]],
    created_at: str,
) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        INSERT INTO experiment_snapshots
            (cycle_number, source_env, capture_scope, markets_json, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (cycle_number, source_env, capture_scope, json.dumps(markets), created_at),
    )
    conn.commit()
    conn.close()


def _run_script(experiment_db: Path, paper_db: Path, today: str) -> dict:
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--json",
            "--today",
            today,
            "--experiment-db",
            str(experiment_db),
            "--paper-db",
            str(paper_db),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_selection_prefers_clean_public_capture_over_legacy_fallback(tmp_path):
    experiment_db = tmp_path / "experiment.db"
    paper_db = tmp_path / "paper.db"
    _init_experiment_db(experiment_db)
    init_db(paper_db).close()

    _insert_snapshot(
        experiment_db,
        cycle_number=999011,
        source_env="paper",
        capture_scope="full_market_observation",
        markets=[{"city": "CHI", "target_date": "2026-04-10"}],
        created_at="2026-04-10T00:00:00+00:00",
    )
    _insert_snapshot(
        experiment_db,
        cycle_number=999100,
        source_env="public_capture",
        capture_scope="full_market_observation",
        markets=[{"city": "NYC", "target_date": "2026-04-11"}],
        created_at="2026-04-10T01:00:00+00:00",
    )

    payload = _run_script(experiment_db, paper_db, "2026-04-12")

    assert payload["selection_source"] == "public_capture"
    assert payload["eligible_pairs"] == [{"city": "NYC", "target_date": "2026-04-11"}]


def test_target_date_equal_today_is_excluded(tmp_path):
    experiment_db = tmp_path / "experiment.db"
    paper_db = tmp_path / "paper.db"
    _init_experiment_db(experiment_db)
    init_db(paper_db).close()

    _insert_snapshot(
        experiment_db,
        cycle_number=999100,
        source_env="public_capture",
        capture_scope="full_market_observation",
        markets=[{"city": "NYC", "target_date": "2026-04-11"}],
        created_at="2026-04-10T01:00:00+00:00",
    )

    payload = _run_script(experiment_db, paper_db, "2026-04-11")

    assert payload["eligible_pair_count"] == 0
    assert payload["missing_pair_count"] == 0


def test_target_date_before_today_is_included_and_dry_run_is_noop(tmp_path):
    experiment_db = tmp_path / "experiment.db"
    paper_db = tmp_path / "paper.db"
    _init_experiment_db(experiment_db)
    init_db(paper_db).close()

    _insert_snapshot(
        experiment_db,
        cycle_number=999100,
        source_env="public_capture",
        capture_scope="full_market_observation",
        markets=[{"city": "NYC", "target_date": "2026-04-10"}],
        created_at="2026-04-10T01:00:00+00:00",
    )

    payload = _run_script(experiment_db, paper_db, "2026-04-11")

    assert payload["mode"] == "dry_run"
    assert payload["eligible_pairs"] == [{"city": "NYC", "target_date": "2026-04-10"}]
    assert payload["writes_applied"] == 0

    conn = sqlite3.connect(paper_db)
    count = conn.execute("SELECT COUNT(*) FROM settlement_cache").fetchone()[0]
    conn.close()
    assert count == 0
