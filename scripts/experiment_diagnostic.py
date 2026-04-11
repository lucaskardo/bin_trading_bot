#!/usr/bin/env python3
"""
Experiment platform diagnostic script.

Usage:
    python3 scripts/experiment_diagnostic.py [--repair] [--settle]

Checks:
  [OK]/[FAIL] for each health dimension.
  --repair: self-heal corrupt DB or recreate missing tables
  --settle: run settle_frontier_decisions against paper_bot.db (read-only)
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

# Ensure repo root is in sys.path
_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

import experiments.storage as _exp_storage
from experiments.storage import _open_experiment_connection
from experiments.health import _REQUIRED_TABLES, verify_experiment_db


_GATE1_REQUIRED_MARKET_FIELDS = {
    "city",
    "target_date",
    "ticker",
    "market_type",
    "high_f",
    "market_price",
}
_GATE1_REQUIRED_FORECAST_FIELDS = {
    "city",
    "target_date",
    "predicted_high_f",
}
_GATE1_MIN_FULL_MARKET_ROWS = 10
_GATEA_PHASE = "clean_corpus_gate_a_readiness"
_GATEA_LEGACY_FALLBACK_MIN_ROWS = 10


def _experiment_db_path() -> Path:
    return _exp_storage.EXPERIMENT_DB_PATH


def _paper_db_path() -> Path:
    return _REPO / "data" / "paper_bot.db"


def _public_capture_corpus_rule() -> dict:
    from polymarket_public_capture_once import PUBLIC_CAPTURE_CORPUS_RULE

    return PUBLIC_CAPTURE_CORPUS_RULE


def _safe_json_loads(raw: str | None, fallback):
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except Exception:
        return fallback


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _safe_markets(raw: str | None) -> list[dict]:
    payload = _safe_json_loads(raw, [])
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


def _build_corpus_summary(snapshot_rows: list[sqlite3.Row]) -> dict:
    markets: list[dict] = []
    target_dates: set[str] = set()
    city_date_pairs: set[tuple[str, str]] = set()

    for row in snapshot_rows:
        row_markets = _safe_markets(row["markets_json"])
        markets.extend(row_markets)
        for market in row_markets:
            city = market.get("city")
            target_date = market.get("target_date")
            if target_date:
                target_dates.add(str(target_date))
            if city and target_date:
                city_date_pairs.add((str(city), str(target_date)))

    return {
        "snapshot_rows": len(snapshot_rows),
        "market_rows": len(markets),
        "city_date_pairs": sorted(
            ({"city": city, "target_date": target_date} for city, target_date in city_date_pairs),
            key=lambda item: (item["target_date"], item["city"]),
        ),
        "distinct_city_date_pairs": len(city_date_pairs),
        "earliest_target_date": min(target_dates) if target_dates else None,
        "latest_target_date": max(target_dates) if target_dates else None,
        "distinct_target_dates": len(target_dates),
    }


def _load_settlement_summary() -> dict:
    paper_db_path = _paper_db_path()
    summary = {
        "paper_db_path": str(paper_db_path),
        "settlement_cache_rows": 0,
        "settled_rows": 0,
        "settled_city_date_pairs": [],
    }
    if not paper_db_path.exists():
        return summary

    conn = sqlite3.connect(str(paper_db_path))
    conn.row_factory = sqlite3.Row
    try:
        if not _table_exists(conn, "settlement_cache"):
            return summary

        rows = conn.execute(
            "SELECT city, target_date, actual_high_f FROM settlement_cache"
        ).fetchall()
        summary["settlement_cache_rows"] = len(rows)

        settled_pairs: set[tuple[str, str]] = set()
        for row in rows:
            if row["actual_high_f"] is None:
                continue
            city = row["city"]
            target_date = row["target_date"]
            if city and target_date:
                settled_pairs.add((str(city), str(target_date)))

        summary["settled_rows"] = len(settled_pairs)
        summary["settled_city_date_pairs"] = sorted(
            ({"city": city, "target_date": target_date} for city, target_date in settled_pairs),
            key=lambda item: (item["target_date"], item["city"]),
        )
        return summary
    finally:
        conn.close()


def _decision_summary(conn: sqlite3.Connection) -> dict:
    summary = {
        "decision_rows": 0,
        "settled_decision_rows": 0,
    }
    if not _table_exists(conn, "experiment_decisions"):
        return summary

    row = conn.execute(
        "SELECT COUNT(*) AS decision_rows, "
        "SUM(CASE WHEN classification IS NOT NULL THEN 1 ELSE 0 END) AS settled_decision_rows "
        "FROM experiment_decisions"
    ).fetchone()
    summary["decision_rows"] = int(row["decision_rows"] or 0)
    summary["settled_decision_rows"] = int(row["settled_decision_rows"] or 0)
    return summary


def build_gatea_readiness_report(today: date | None = None) -> dict:
    current_day = (today or datetime.now(timezone.utc).date()).isoformat()
    report = {
        "phase": _GATEA_PHASE,
        "as_of_date": current_day,
        "db_path": str(_experiment_db_path()),
        "classification": "NOT_READY",
        "clean_corpus_rule": _public_capture_corpus_rule(),
        "baseline": {
            "total_public_capture_rows": 0,
            "non_empty_public_capture_rows": 0,
            "excluded_empty_public_capture_rows": 0,
            "earliest_target_date": None,
            "latest_target_date": None,
            "distinct_target_dates": 0,
            "distinct_city_date_pairs": 0,
        },
        "legacy_fallback": None,
        "settlement_status": {
            "paper_db_path": str(_paper_db_path()),
            "settlement_cache_rows": 0,
            "settled_rows": 0,
            "settled_city_date_pairs": [],
        },
        "decision_status": {
            "decision_rows": 0,
            "settled_decision_rows": 0,
        },
        "actionable_subset": {
            "status": "none",
            "settled_city_date_pairs": 0,
            "pairs": [],
        },
        "current_blocker": None,
        "next_allowed_step": None,
    }

    db_path = _experiment_db_path()
    if not db_path.exists():
        report["current_blocker"] = f"Experiment DB not found at {db_path}"
        report["next_allowed_step"] = (
            "Restore or create the repo-local experiment DB, then rerun "
            "`python scripts/experiment_diagnostic.py --gatea-readiness --json`."
        )
        return report

    try:
        conn = _open_experiment_connection(db_path)
    except Exception as exc:
        report["current_blocker"] = f"Experiment DB open failed: {exc}"
        report["next_allowed_step"] = (
            "Repair the experiment DB, then rerun "
            "`python scripts/experiment_diagnostic.py --gatea-readiness --json`."
        )
        return report

    try:
        if not _table_exists(conn, "experiment_snapshots"):
            report["current_blocker"] = "experiment_snapshots table is missing"
            report["next_allowed_step"] = (
                "Recreate the experiment DB tables, then rerun "
                "`python scripts/experiment_diagnostic.py --gatea-readiness --json`."
            )
            return report

        snapshot_rows = conn.execute(
            "SELECT cycle_number, source_env, capture_scope, markets_json "
            "FROM experiment_snapshots ORDER BY created_at ASC, cycle_number ASC"
        ).fetchall()
        public_capture_rows = [row for row in snapshot_rows if row["source_env"] == "public_capture"]
        clean_public_capture_rows = [
            row for row in public_capture_rows if row["markets_json"] != "[]"
        ]

        baseline = _build_corpus_summary(clean_public_capture_rows)
        report["baseline"] = {
            "total_public_capture_rows": len(public_capture_rows),
            "non_empty_public_capture_rows": len(clean_public_capture_rows),
            "excluded_empty_public_capture_rows": len(public_capture_rows) - len(clean_public_capture_rows),
            "earliest_target_date": baseline["earliest_target_date"],
            "latest_target_date": baseline["latest_target_date"],
            "distinct_target_dates": baseline["distinct_target_dates"],
            "distinct_city_date_pairs": baseline["distinct_city_date_pairs"],
        }

        if len(clean_public_capture_rows) < _GATEA_LEGACY_FALLBACK_MIN_ROWS:
            fallback_rows = [
                row for row in snapshot_rows
                if (
                    (row["source_env"] == "public_capture" and row["markets_json"] != "[]")
                    or (
                        row["capture_scope"] == "full_market_observation"
                        and int(row["cycle_number"] or 0) >= 999011
                        and row["markets_json"] != "[]"
                    )
                )
            ]
            fallback_summary = _build_corpus_summary(fallback_rows)
            source_env_counts: dict[str, int] = {}
            for row in fallback_rows:
                source_env = str(row["source_env"] or "unknown")
                source_env_counts[source_env] = source_env_counts.get(source_env, 0) + 1
            report["legacy_fallback"] = {
                "snapshot_rows": fallback_summary["snapshot_rows"],
                "market_rows": fallback_summary["market_rows"],
                "distinct_city_date_pairs": fallback_summary["distinct_city_date_pairs"],
                "earliest_target_date": fallback_summary["earliest_target_date"],
                "latest_target_date": fallback_summary["latest_target_date"],
                "distinct_target_dates": fallback_summary["distinct_target_dates"],
                "source_env_snapshot_rows": source_env_counts,
            }

        report["settlement_status"] = _load_settlement_summary()
        report["decision_status"] = _decision_summary(conn)

        clean_pairs = {
            (item["city"], item["target_date"]) for item in baseline["city_date_pairs"]
        }
        settled_pairs = {
            (item["city"], item["target_date"])
            for item in report["settlement_status"]["settled_city_date_pairs"]
        }
        actionable_pairs = sorted(
            {"city": city, "target_date": target_date}
            for city, target_date in (clean_pairs & settled_pairs)
        )
        report["actionable_subset"] = {
            "status": "settled" if actionable_pairs else "none_settled",
            "settled_city_date_pairs": len(actionable_pairs),
            "pairs": actionable_pairs,
        }

        if not clean_public_capture_rows:
            report["current_blocker"] = (
                "No non-empty `public_capture` snapshots exist under the clean corpus rule."
            )
            report["next_allowed_step"] = (
                "Keep the public collector running until it records a non-empty `public_capture` "
                "snapshot, then rerun `python scripts/experiment_diagnostic.py --gatea-readiness --json`."
            )
            return report

        clean_target_dates = [
            item["target_date"] for item in baseline["city_date_pairs"] if item["target_date"] <= current_day
        ]
        if not clean_target_dates:
            report["current_blocker"] = (
                "No clean `public_capture` city/date pair has reached settlement time yet; "
                f"clean target dates start at {baseline['earliest_target_date']} and today is {current_day}."
            )
            report["next_allowed_step"] = (
                "Wait for at least one clean `public_capture` target date to pass, populate "
                "`paper_bot.db:settlement_cache` for the matching city/date pairs, then rerun "
                "`python scripts/experiment_diagnostic.py --gatea-readiness --json`."
            )
            return report

        if not actionable_pairs:
            report["current_blocker"] = (
                "Clean `public_capture` rows have matured target dates, but no matching settled "
                "city/date pair exists in `paper_bot.db:settlement_cache` yet."
            )
            report["next_allowed_step"] = (
                "Fetch official settlement truth for the matured clean `public_capture` city/date "
                "pairs, then rerun `python scripts/experiment_diagnostic.py --gatea-readiness --json`."
            )
            return report

        report["classification"] = "READY"
        report["current_blocker"] = None
        report["next_allowed_step"] = (
            "Inspect the settled clean `public_capture` subset for exact city-to-station mapping, "
            "target-date semantics, and contract threshold/bin semantics before expanding Gate A work."
        )
        return report
    finally:
        conn.close()


def build_gate1_preflight_report() -> dict:
    report = {
        "db_path": str(_experiment_db_path()),
        "classification": "BLOCKED",
        "total_snapshot_rows": 0,
        "full_market_observation_rows": 0,
        "timestamp_coverage": {"min_created_at": None, "max_created_at": None},
        "cities": [],
        "target_dates": [],
        "payload_fields": {
            "markets": [],
            "forecasts_summary": [],
            "signals": [],
            "official_orders": [],
        },
        "reasons": [],
    }

    db_path = _experiment_db_path()
    report["db_path"] = str(db_path)

    if not db_path.exists():
        report["reasons"].append(f"DB not found at {db_path}")
        return report

    try:
        conn = _open_experiment_connection(db_path)
    except Exception as exc:
        report["reasons"].append(f"DB open failed: {exc}")
        return report

    try:
        if not _table_exists(conn, "experiment_snapshots"):
            report["reasons"].append("experiment_snapshots table is missing")
            return report

        total_rows = int(
            conn.execute("SELECT COUNT(*) FROM experiment_snapshots").fetchone()[0] or 0
        )
        report["total_snapshot_rows"] = total_rows

        if total_rows == 0:
            report["reasons"].append("experiment_snapshots exists but has zero rows")
            return report

        rows = conn.execute(
            "SELECT capture_scope, created_at, markets_json, forecasts_summary_json, "
            "signals_json, official_orders_json "
            "FROM experiment_snapshots "
            "WHERE capture_scope='full_market_observation' "
            "ORDER BY created_at ASC"
        ).fetchall()

        full_rows = len(rows)
        report["full_market_observation_rows"] = full_rows

        if full_rows == 0:
            report["reasons"].append(
                "no rows captured with capture_scope='full_market_observation'"
            )
            return report

        created_at_values = [r["created_at"] for r in rows if r["created_at"]]
        if created_at_values:
            report["timestamp_coverage"] = {
                "min_created_at": min(created_at_values),
                "max_created_at": max(created_at_values),
            }

        cities: set[str] = set()
        target_dates: set[str] = set()
        market_fields: set[str] = set()
        forecast_fields: set[str] = set()
        signal_fields: set[str] = set()
        order_fields: set[str] = set()

        for row in rows:
            markets = _safe_json_loads(row["markets_json"], [])
            forecasts = _safe_json_loads(row["forecasts_summary_json"], [])
            signals = _safe_json_loads(row["signals_json"], [])
            orders = _safe_json_loads(row["official_orders_json"], [])

            if isinstance(markets, list):
                for market in markets:
                    if not isinstance(market, dict):
                        continue
                    market_fields.update(str(k) for k in market.keys())
                    city = market.get("city")
                    target_date = market.get("target_date")
                    if city:
                        cities.add(str(city))
                    if target_date:
                        target_dates.add(str(target_date))

            if isinstance(forecasts, list):
                for forecast in forecasts:
                    if not isinstance(forecast, dict):
                        continue
                    forecast_fields.update(str(k) for k in forecast.keys())
                    city = forecast.get("city")
                    target_date = forecast.get("target_date")
                    if city:
                        cities.add(str(city))
                    if target_date:
                        target_dates.add(str(target_date))

            if isinstance(signals, list):
                for signal in signals:
                    if not isinstance(signal, dict):
                        continue
                    signal_fields.update(str(k) for k in signal.keys())

            if isinstance(orders, list):
                for order in orders:
                    if not isinstance(order, dict):
                        continue
                    order_fields.update(str(k) for k in order.keys())

        report["cities"] = sorted(cities)
        report["target_dates"] = sorted(target_dates)
        report["payload_fields"] = {
            "markets": sorted(market_fields),
            "forecasts_summary": sorted(forecast_fields),
            "signals": sorted(signal_fields),
            "official_orders": sorted(order_fields),
        }

        missing_market = sorted(_GATE1_REQUIRED_MARKET_FIELDS - market_fields)
        missing_forecast = sorted(_GATE1_REQUIRED_FORECAST_FIELDS - forecast_fields)

        if full_rows < _GATE1_MIN_FULL_MARKET_ROWS:
            report["reasons"].append(
                f"only {full_rows} full-market rows; need at least "
                f"{_GATE1_MIN_FULL_MARKET_ROWS} for a minimally honest retrospective sample"
            )
        if len(cities) == 0:
            report["reasons"].append("no city values found in full-market payloads")
        if len(target_dates) == 0:
            report["reasons"].append("no target_date values found in full-market payloads")
        if missing_market:
            report["reasons"].append(
                f"markets_json missing Gate -1 fields: {', '.join(missing_market)}"
            )
        if missing_forecast:
            report["reasons"].append(
                "forecasts_summary_json missing Gate -1 fields: "
                + ", ".join(missing_forecast)
            )
        if report["timestamp_coverage"]["min_created_at"] is None:
            report["reasons"].append("full-market rows have no created_at timestamps")

        report["classification"] = "SUFFICIENT" if not report["reasons"] else "INSUFFICIENT"
        return report
    finally:
        conn.close()


def print_gate1_preflight_report(report: dict) -> None:
    print("GATE -1 SNAPSHOT PREFLIGHT")
    print(f"  DB: {report['db_path']}")
    print(f"  Classification: {report['classification']}")
    print(f"  Snapshot rows: {report['total_snapshot_rows']}")
    print(f"  Full-market rows: {report['full_market_observation_rows']}")
    ts = report["timestamp_coverage"]
    print(
        "  Timestamp coverage: "
        f"{ts['min_created_at']} -> {ts['max_created_at']}"
    )
    print(f"  Cities ({len(report['cities'])}): {', '.join(report['cities']) or '(none)'}")
    print(
        f"  Target dates ({len(report['target_dates'])}): "
        f"{', '.join(report['target_dates']) or '(none)'}"
    )
    payload_fields = report["payload_fields"]
    print(f"  Market fields: {', '.join(payload_fields['markets']) or '(none)'}")
    print(
        "  Forecast summary fields: "
        f"{', '.join(payload_fields['forecasts_summary']) or '(none)'}"
    )
    print(f"  Signal fields: {', '.join(payload_fields['signals']) or '(none)'}")
    print(
        "  Official order fields: "
        f"{', '.join(payload_fields['official_orders']) or '(none)'}"
    )
    if report["reasons"]:
        print("  Reasons:")
        for reason in report["reasons"]:
            print(f"    - {reason}")


def print_gatea_readiness_report(report: dict) -> None:
    print("GATE A CLEAN-CORPUS READINESS")
    print(f"  Phase: {report['phase']}")
    print(f"  As of date: {report['as_of_date']}")
    print(f"  Classification: {report['classification']}")
    print(f"  DB: {report['db_path']}")
    baseline = report["baseline"]
    print(
        "  Public-capture rows: "
        f"{baseline['total_public_capture_rows']} total, "
        f"{baseline['non_empty_public_capture_rows']} non-empty, "
        f"{baseline['excluded_empty_public_capture_rows']} excluded-empty"
    )
    print(
        "  Clean target-date coverage: "
        f"{baseline['earliest_target_date']} -> {baseline['latest_target_date']} "
        f"({baseline['distinct_target_dates']} distinct dates, "
        f"{baseline['distinct_city_date_pairs']} city/date pairs)"
    )
    if report["legacy_fallback"]:
        fallback = report["legacy_fallback"]
        print(
            "  Legacy fallback: "
            f"{fallback['snapshot_rows']} rows, {fallback['market_rows']} markets, "
            f"{fallback['earliest_target_date']} -> {fallback['latest_target_date']}"
        )
    settlement = report["settlement_status"]
    print(
        "  Settlement cache: "
        f"{settlement['settlement_cache_rows']} rows, "
        f"{settlement['settled_rows']} settled city/date pairs"
    )
    decisions = report["decision_status"]
    print(
        "  Experiment decisions: "
        f"{decisions['decision_rows']} rows, {decisions['settled_decision_rows']} classified"
    )
    actionable = report["actionable_subset"]
    print(
        "  Actionable subset: "
        f"{actionable['status']} ({actionable['settled_city_date_pairs']} settled city/date pairs)"
    )
    print(f"  Current blocker: {report['current_blocker'] or '(none)'}")
    print(f"  Next allowed step: {report['next_allowed_step'] or '(none)'}")


def check_db_exists() -> tuple[bool, str]:
    db_path = _experiment_db_path()
    if not db_path.exists():
        return False, f"DB not found at {db_path}"
    try:
        conn = sqlite3.connect(str(db_path))
        conn.execute("SELECT 1")
        conn.close()
        size_mb = db_path.stat().st_size / (1024 * 1024)
        return True, f"DB exists ({size_mb:.1f} MB)"
    except sqlite3.DatabaseError as exc:
        return False, f"DB corrupt: {exc}"


def check_tables() -> tuple[bool, str]:
    try:
        conn = _open_experiment_connection(_experiment_db_path())
        ok, msg = verify_experiment_db(conn)
        conn.close()
        return ok, msg
    except Exception as exc:
        return False, str(exc)


def check_snapshots() -> tuple[bool, str]:
    try:
        conn = _open_experiment_connection(_experiment_db_path())
        count = conn.execute("SELECT COUNT(*) FROM experiment_snapshots").fetchone()[0]
        latest = conn.execute("SELECT MAX(created_at) FROM experiment_snapshots").fetchone()[0]
        conn.close()
        if count == 0:
            return False, "No snapshots captured yet"
        return True, f"{count} snapshots, latest: {latest}"
    except Exception as exc:
        return False, str(exc)


def check_decisions() -> tuple[bool, str]:
    try:
        conn = _open_experiment_connection(_experiment_db_path())
        total = conn.execute("SELECT COUNT(*) FROM experiment_decisions").fetchone()[0]
        settled = conn.execute(
            "SELECT COUNT(*) FROM experiment_decisions WHERE classification IS NOT NULL"
        ).fetchone()[0]
        conn.close()
        if total == 0:
            return False, "No decisions recorded yet"
        return True, f"{total} decisions, {settled} settled"
    except Exception as exc:
        return False, str(exc)


def check_freshness() -> tuple[bool, str]:
    try:
        conn = _open_experiment_connection(_experiment_db_path())
        latest = conn.execute("SELECT MAX(created_at) FROM experiment_snapshots").fetchone()[0]
        conn.close()
        if latest is None:
            return False, "No snapshots to check freshness"
        latest_dt = datetime.fromisoformat(latest.replace("Z", "+00:00"))
        age = datetime.now(timezone.utc) - latest_dt
        if age > timedelta(hours=2):
            return False, f"Latest snapshot is {age} old (threshold: 2h)"
        return True, f"Latest snapshot {age.seconds // 60}m old"
    except Exception as exc:
        return False, str(exc)


def check_no_contamination() -> tuple[bool, str]:
    contamination = []
    for db_path in [Path("data/paper_bot.db"), Path("data/bot.db")]:
        if not db_path.exists():
            continue
        try:
            conn = sqlite3.connect(str(db_path))
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            conn.close()
            found = _REQUIRED_TABLES & tables
            if found:
                contamination.append(f"{db_path}: {found}")
        except Exception:
            pass
    if contamination:
        return False, f"CONTAMINATION: {contamination}"
    return True, "No experiment tables in official DBs"


def check_capture_health() -> tuple[bool, str]:
    try:
        conn = _open_experiment_connection(_experiment_db_path())
        try:
            rows = conn.execute(
                "SELECT capture_ms, status FROM experiment_health_log ORDER BY id DESC LIMIT 100"
            ).fetchall()
        except sqlite3.OperationalError:
            conn.close()
            return True, "No health log yet"

        if not rows:
            conn.close()
            return True, "No health log entries yet"

        failed_recent = sum(1 for r in rows if r["status"] != "ok")
        ms_values = [float(r["capture_ms"] or 0.0) for r in rows]
        ms_values.sort()
        p95 = ms_values[int(len(ms_values) * 0.95)] if ms_values else 0.0
        conn.close()

        if failed_recent > 3:
            return False, f"{failed_recent}/100 recent captures failed, p95={p95:.0f}ms"
        return True, f"{failed_recent}/100 recent failures, p95={p95:.0f}ms"
    except Exception as exc:
        return False, str(exc)


def check_db_size() -> tuple[bool, str]:
    import experiments.storage as _exp_storage
    path = _exp_storage.EXPERIMENT_DB_PATH
    if not path.exists():
        return False, "DB not found"
    size_mb = path.stat().st_size / (1024 * 1024)
    if size_mb > 100:
        return False, f"DB is {size_mb:.1f} MB (threshold: 100 MB)"
    return True, f"DB size: {size_mb:.1f} MB"


def do_repair() -> None:
    print("[repair] Checking experiment DB...")
    db_path = _experiment_db_path()
    if not db_path.exists():
        print("[repair] DB not found — creating fresh")
        from experiments.storage import init_experiment_db
        init_experiment_db(db_path)
        print("[repair] Fresh DB created")
        return

    try:
        conn = sqlite3.connect(str(db_path))
        conn.execute("SELECT 1")
        conn.close()
        # DB is readable — run init to create any missing tables
        from experiments.storage import init_experiment_db
        init_experiment_db(db_path)
        print("[repair] Tables verified/created")
    except sqlite3.DatabaseError:
        from experiments.health import self_heal_db
        conn = self_heal_db(db_path)
        if conn:
            print("[repair] Self-healed corrupt DB")
        else:
            print("[repair] ERROR: self-heal failed")


def do_settle() -> None:
    paper_db = Path("data/paper_bot.db")
    if not paper_db.exists():
        print("[settle] paper_bot.db not found — skipping")
        return
    try:
        from experiments.storage import init_experiment_db
        from experiments.frontier import settle_frontier_decisions
        from state.db import _open_connection
        exp_conn = init_experiment_db(_experiment_db_path())
        off_conn = _open_connection(paper_db)
        settled = settle_frontier_decisions(exp_conn, off_conn)
        print(f"[settle] Settled {settled} decisions")
    except Exception as exc:
        print(f"[settle] Error: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Experiment platform diagnostic")
    parser.add_argument("--repair", action="store_true", help="Self-heal corrupt or missing DB")
    parser.add_argument("--settle", action="store_true", help="Settle frontier decisions")
    parser.add_argument(
        "--gate1-preflight",
        action="store_true",
        help="Inventory full-market snapshot coverage for Gate -1 readiness",
    )
    parser.add_argument(
        "--gatea-readiness",
        action="store_true",
        help="Report clean-corpus Gate A readiness using the public_capture-first rule",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON for readiness-style commands",
    )
    args = parser.parse_args()

    if args.repair:
        do_repair()
        return

    if args.settle:
        do_settle()
        return

    if args.gate1_preflight:
        report = build_gate1_preflight_report()
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print_gate1_preflight_report(report)
        sys.exit(0 if report["classification"] == "SUFFICIENT" else 1)

    if args.gatea_readiness:
        report = build_gatea_readiness_report()
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print_gatea_readiness_report(report)
        sys.exit(0 if report["classification"] == "READY" else 1)

    checks = [
        ("DB exists", check_db_exists),
        ("Tables", check_tables),
        ("Snapshots", check_snapshots),
        ("Decisions", check_decisions),
        ("Freshness", check_freshness),
        ("No contamination", check_no_contamination),
        ("Capture health", check_capture_health),
        ("DB size", check_db_size),
    ]

    passed = 0
    failed = 0
    for name, fn in checks:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, str(exc)
        status = "[OK]  " if ok else "[FAIL]"
        print(f"{status} {name}: {detail}")
        if ok:
            passed += 1
        else:
            failed += 1

    print(f"\n{passed}/{passed + failed} checks passed")
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()
