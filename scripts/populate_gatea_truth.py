#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EXPERIMENT_DB = REPO_ROOT / "data" / "experiment_platform.db"
DEFAULT_PAPER_DB = REPO_ROOT / "data" / "paper_bot.db"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import clients.nws_settlement as nws_settlement
from clients.nws_settlement import SettlementError, fetch_settlement
from scripts.polymarket_public_capture_once import PUBLIC_CAPTURE_CORPUS_RULE
from state.db import init_db


def _safe_markets(raw: str | None) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except Exception:
        return []
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def _row_pairs(rows: list[sqlite3.Row]) -> list[dict[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for row in rows:
        for market in _safe_markets(row["markets_json"]):
            city = market.get("city")
            target_date = market.get("target_date")
            if city and target_date:
                pairs.add((str(city), str(target_date)))
    return [
        {"city": city, "target_date": target_date}
        for city, target_date in sorted(pairs, key=lambda item: (item[1], item[0]))
    ]


def select_truth_population_pairs(
    experiment_conn: sqlite3.Connection,
    today: date,
) -> dict[str, Any]:
    rows = experiment_conn.execute(
        "SELECT cycle_number, source_env, capture_scope, markets_json "
        "FROM experiment_snapshots ORDER BY created_at ASC, cycle_number ASC"
    ).fetchall()

    clean_public_capture_rows = [
        row
        for row in rows
        if row["source_env"] == "public_capture" and row["markets_json"] != "[]"
    ]
    legacy_rows = [
        row
        for row in rows
        if (
            row["capture_scope"] == "full_market_observation"
            and int(row["cycle_number"] or 0) >= 999011
            and row["markets_json"] != "[]"
        )
    ]

    selected_rows = clean_public_capture_rows or legacy_rows
    selected_source = "public_capture" if clean_public_capture_rows else "legacy_fallback"
    candidate_pairs = _row_pairs(selected_rows)
    eligible_pairs = [
        pair for pair in candidate_pairs if pair["target_date"] < today.isoformat()
    ]

    return {
        "selection_source": selected_source,
        "candidate_pairs": candidate_pairs,
        "eligible_pairs": eligible_pairs,
        "candidate_pair_count": len(candidate_pairs),
        "eligible_pair_count": len(eligible_pairs),
    }


def _existing_pairs(paper_conn: sqlite3.Connection) -> set[tuple[str, str]]:
    rows = paper_conn.execute(
        "SELECT city, target_date FROM settlement_cache"
    ).fetchall()
    return {(str(row["city"]), str(row["target_date"])) for row in rows}


def build_population_plan(
    experiment_db_path: Path,
    paper_db_path: Path,
    today: date | None = None,
) -> dict[str, Any]:
    current_day = today or datetime.now(timezone.utc).date()
    experiment_conn = sqlite3.connect(str(experiment_db_path))
    experiment_conn.row_factory = sqlite3.Row
    try:
        selection = select_truth_population_pairs(experiment_conn, current_day)
    finally:
        experiment_conn.close()

    paper_conn = init_db(paper_db_path)
    paper_conn.row_factory = sqlite3.Row
    try:
        existing_pairs = _existing_pairs(paper_conn)
    finally:
        paper_conn.close()

    missing_pairs = [
        pair
        for pair in selection["eligible_pairs"]
        if (pair["city"], pair["target_date"]) not in existing_pairs
    ]

    return {
        "as_of_date": current_day.isoformat(),
        "experiment_db": str(experiment_db_path),
        "paper_db": str(paper_db_path),
        "selection_rule": PUBLIC_CAPTURE_CORPUS_RULE,
        "selection_source": selection["selection_source"],
        "candidate_pair_count": selection["candidate_pair_count"],
        "eligible_pair_count": selection["eligible_pair_count"],
        "existing_settlement_pair_count": len(existing_pairs),
        "missing_pair_count": len(missing_pairs),
        "eligible_pairs": selection["eligible_pairs"],
        "missing_pairs": missing_pairs,
    }


def populate_settlement_cache(
    paper_db_path: Path,
    pairs: list[dict[str, str]],
) -> dict[str, Any]:
    inserted = 0
    skipped = 0
    failed: list[dict[str, str]] = []
    original_override = nws_settlement._DB_PATH_OVERRIDE
    nws_settlement._DB_PATH_OVERRIDE = paper_db_path
    try:
        for pair in pairs:
            city = pair["city"]
            target_date = pair["target_date"]
            try:
                result = fetch_settlement(city, target_date)
            except (SettlementError, KeyError, Exception) as exc:
                failed.append(
                    {
                        "city": city,
                        "target_date": target_date,
                        "error": str(exc),
                    }
                )
                continue

            if result.get("source") == "cache":
                skipped += 1
            else:
                inserted += 1
    finally:
        nws_settlement._DB_PATH_OVERRIDE = original_override

    return {
        "inserted_pairs": inserted,
        "cached_pairs": skipped,
        "failed_pairs": failed,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Populate paper_bot settlement_cache for matured clean public_capture "
            "city/date pairs. Defaults to dry-run."
        )
    )
    parser.add_argument("--write", action="store_true", help="Fetch truth and write settlement_cache")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--today", help="Override as-of date (YYYY-MM-DD) for testing")
    parser.add_argument("--experiment-db", default=str(DEFAULT_EXPERIMENT_DB))
    parser.add_argument("--paper-db", default=str(DEFAULT_PAPER_DB))
    args = parser.parse_args()

    today = date.fromisoformat(args.today) if args.today else None
    plan = build_population_plan(
        experiment_db_path=Path(args.experiment_db),
        paper_db_path=Path(args.paper_db),
        today=today,
    )

    result: dict[str, Any] = {
        "mode": "write" if args.write else "dry_run",
        **plan,
        "writes_attempted": False,
        "writes_applied": 0,
        "cached_pairs": 0,
        "failed_pairs": [],
    }

    if args.write and plan["missing_pairs"]:
        writes = populate_settlement_cache(Path(args.paper_db), plan["missing_pairs"])
        result["writes_attempted"] = True
        result["writes_applied"] = writes["inserted_pairs"]
        result["cached_pairs"] = writes["cached_pairs"]
        result["failed_pairs"] = writes["failed_pairs"]
    elif args.write:
        result["writes_attempted"] = True

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"Mode: {result['mode']}")
        print(f"As of date: {result['as_of_date']}")
        print(f"Selection source: {result['selection_source']}")
        print(f"Candidate pairs: {result['candidate_pair_count']}")
        print(f"Eligible pairs (target_date < today): {result['eligible_pair_count']}")
        print(f"Missing settlement pairs: {result['missing_pair_count']}")
        if args.write:
            print(f"Writes applied: {result['writes_applied']}")
            print(f"Cached pairs: {result['cached_pairs']}")
            print(f"Failed pairs: {len(result['failed_pairs'])}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
