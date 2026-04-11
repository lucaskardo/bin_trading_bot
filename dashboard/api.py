"""
Dashboard API server — Flask micro-server reading from bot.db.

Start with:
    cd /path/to/this/repo
    python dashboard/api.py

Then open dashboard/index.html in a browser.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
SCRIPTS_DIR = REPO_ROOT / "scripts"

# Allow running from project root or dashboard/ directory
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(SCRIPTS_DIR))

try:
    from flask import Flask, jsonify, request, send_from_directory
    from flask.wrappers import Response
except ImportError:
    print("Flask not installed. Run: pip install flask", file=sys.stderr)
    sys.exit(1)

# Last-cycle summary written by main.py via _write_last_cycle()
_LAST_CYCLE: dict = {}

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False

from risk.guards import estimate_portfolio_var95
from research.autoresearch import recent_autoresearch_summary
from shared.params import PARAMS
import experiment_diagnostic
import populate_gatea_truth

DB_PATH = str(REPO_ROOT / "data" / "paper_bot.db")

_DASHBOARD_DIR = Path(__file__).resolve().parent


@app.route("/")
def serve_index():
    return send_from_directory(str(_DASHBOARD_DIR), "index.html")

# CORS for local development
@app.after_request
def add_cors(response: Response) -> Response:
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


def _conn() -> sqlite3.Connection:
    from state.db import _open_connection
    return _open_connection(Path(DB_PATH))


@contextmanager
def _db():
    """Open a DB connection, commit on success, rollback on exception, always close."""
    conn = _conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _rows(query: str, params: tuple = ()) -> list[dict]:
    try:
        with _db() as c:
            return [dict(r) for r in c.execute(query, params).fetchall()]
    except Exception as exc:
        return [{"error": str(exc)}]


def _one(query: str, params: tuple = ()) -> dict:
    try:
        with _db() as c:
            row = c.execute(query, params).fetchone()
            return dict(row) if row else {}
    except Exception as exc:
        return {"error": str(exc)}


def _open_readonly_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.25)
    conn.row_factory = sqlite3.Row
    return conn


def _readonly_rows(db_path: Path, query: str, params: tuple = ()) -> list[dict[str, Any]]:
    conn = _open_readonly_connection(db_path)
    try:
        return [dict(row) for row in conn.execute(query, params).fetchall()]
    finally:
        conn.close()


def _readonly_one(db_path: Path, query: str, params: tuple = ()) -> dict[str, Any]:
    conn = _open_readonly_connection(db_path)
    try:
        row = conn.execute(query, params).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _latest_timestamp(*values: str | None) -> str | None:
    stamped = [(parsed, raw) for raw in values if (parsed := _parse_iso_datetime(raw))]
    if not stamped:
        return None
    return max(stamped, key=lambda item: item[0])[1]


def _freshness_snapshot(timestamp: str | None) -> dict[str, Any]:
    parsed = _parse_iso_datetime(timestamp)
    if not parsed:
        return {"label": "unknown", "age_minutes": None, "stale": True}

    age_minutes = round((datetime.now(timezone.utc) - parsed).total_seconds() / 60.0, 1)
    if age_minutes <= 30:
        label = "fresh"
    elif age_minutes <= 180:
        label = "aging"
    else:
        label = "stale"
    return {"label": label, "age_minutes": age_minutes, "stale": label == "stale"}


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


@contextmanager
def _diagnostic_db_paths(experiment_db_path: Path, paper_db_path: Path):
    original_experiment_db = experiment_diagnostic._exp_storage.EXPERIMENT_DB_PATH
    original_paper_db_path = experiment_diagnostic._paper_db_path
    experiment_diagnostic._exp_storage.EXPERIMENT_DB_PATH = experiment_db_path
    experiment_diagnostic._paper_db_path = lambda: paper_db_path
    try:
        yield
    finally:
        experiment_diagnostic._exp_storage.EXPERIMENT_DB_PATH = original_experiment_db
        experiment_diagnostic._paper_db_path = original_paper_db_path


def _collection_snapshot(experiment_db_path: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    payload: dict[str, Any] = {
        "experiment_db_path": str(experiment_db_path),
        "total_full_market_observation_rows": 0,
        "public_capture_rows": 0,
        "non_empty_public_capture_rows": 0,
        "excluded_empty_public_capture_rows": 0,
        "latest_public_capture_cycle": None,
        "latest_public_capture_market_count": 0,
        "latest_public_capture_created_at": None,
        "latest_snapshot_created_at": None,
        "clean_target_date_range": {"start": None, "end": None},
        "source_env_breakdown": {},
        "distinct_clean_city_date_pairs": 0,
        "distinct_clean_cities": 0,
        "distinct_clean_target_dates": 0,
        "city_date_coverage_summary": "No clean public_capture rows yet.",
    }
    warnings: list[dict[str, str]] = []

    if not experiment_db_path.exists():
        warnings.append(
            {
                "code": "experiment_db_missing",
                "severity": "critical",
                "message": f"Experiment DB is missing at {experiment_db_path}.",
            }
        )
        return payload, warnings

    try:
        rows = _readonly_rows(
            experiment_db_path,
            "SELECT cycle_number, source_env, capture_scope, markets_json, created_at "
            "FROM experiment_snapshots ORDER BY created_at ASC, cycle_number ASC",
        )
    except sqlite3.OperationalError as exc:
        warnings.append(
            {
                "code": "experiment_db_locked",
                "severity": "critical",
                "message": f"Experiment DB could not be read: {exc}",
            }
        )
        return payload, warnings

    payload["total_full_market_observation_rows"] = sum(
        1 for row in rows if row.get("capture_scope") == "full_market_observation"
    )
    payload["source_env_breakdown"] = {}
    for row in rows:
        key = str(row.get("source_env") or "unknown")
        payload["source_env_breakdown"][key] = payload["source_env_breakdown"].get(key, 0) + 1

    public_rows = [row for row in rows if row.get("source_env") == "public_capture"]
    clean_rows = [row for row in public_rows if row.get("markets_json") != "[]"]
    latest_public_row = public_rows[-1] if public_rows else None

    payload["public_capture_rows"] = len(public_rows)
    payload["non_empty_public_capture_rows"] = len(clean_rows)
    payload["excluded_empty_public_capture_rows"] = len(public_rows) - len(clean_rows)
    payload["latest_snapshot_created_at"] = rows[-1]["created_at"] if rows else None

    if latest_public_row:
        latest_markets = _safe_markets(latest_public_row.get("markets_json"))
        payload["latest_public_capture_cycle"] = latest_public_row.get("cycle_number")
        payload["latest_public_capture_market_count"] = len(latest_markets)
        payload["latest_public_capture_created_at"] = latest_public_row.get("created_at")

    clean_pairs: set[tuple[str, str]] = set()
    clean_cities: set[str] = set()
    clean_dates: set[str] = set()
    for row in clean_rows:
        for market in _safe_markets(row.get("markets_json")):
            city = market.get("city")
            target_date = market.get("target_date")
            if city:
                clean_cities.add(str(city))
            if target_date:
                clean_dates.add(str(target_date))
            if city and target_date:
                clean_pairs.add((str(city), str(target_date)))

    payload["distinct_clean_city_date_pairs"] = len(clean_pairs)
    payload["distinct_clean_cities"] = len(clean_cities)
    payload["distinct_clean_target_dates"] = len(clean_dates)
    payload["clean_target_date_range"] = {
        "start": min(clean_dates) if clean_dates else None,
        "end": max(clean_dates) if clean_dates else None,
    }
    if clean_pairs:
        payload["city_date_coverage_summary"] = (
            f"{len(clean_pairs)} clean city/date pairs across {len(clean_cities)} cities "
            f"and {len(clean_dates)} target dates."
        )

    return payload, warnings


def _paper_activity_snapshot(paper_db_path: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    payload: dict[str, Any] = {
        "paper_db_path": str(paper_db_path),
        "latest_cycle": None,
        "latest_decision_audit_at": None,
        "settlement_cache_rows": 0,
    }
    warnings: list[dict[str, str]] = []

    if not paper_db_path.exists():
        warnings.append(
            {
                "code": "paper_db_missing",
                "severity": "critical",
                "message": f"Paper DB is missing at {paper_db_path}.",
            }
        )
        return payload, warnings

    try:
        payload["latest_cycle"] = _readonly_one(
            paper_db_path,
            "SELECT cycle_number, run_type, status, started_at, ended_at, notes "
            "FROM cycle_ledger ORDER BY started_at DESC LIMIT 1",
        ) or None
        payload["latest_decision_audit_at"] = _readonly_one(
            paper_db_path,
            "SELECT MAX(created_at) AS latest_created_at FROM decision_audit",
        ).get("latest_created_at")
        payload["settlement_cache_rows"] = int(
            (_readonly_one(
                paper_db_path,
                "SELECT COUNT(*) AS count FROM settlement_cache",
            ).get("count") or 0)
        )
    except sqlite3.OperationalError as exc:
        warnings.append(
            {
                "code": "paper_db_locked",
                "severity": "critical",
                "message": f"Paper DB could not be read: {exc}",
            }
        )
    return payload, warnings


def _operator_dashboard_payload() -> dict[str, Any]:
    experiment_db_path = DATA_DIR / "experiment_platform.db"
    paper_db_path = Path(DB_PATH)

    collection, collection_warnings = _collection_snapshot(experiment_db_path)
    paper_activity, paper_warnings = _paper_activity_snapshot(paper_db_path)

    with _diagnostic_db_paths(experiment_db_path, paper_db_path):
        gate_minus_1 = experiment_diagnostic.build_gate1_preflight_report()
        gate_a = experiment_diagnostic.build_gatea_readiness_report()

    truth_plan = populate_gatea_truth.build_population_plan(
        experiment_db_path=experiment_db_path,
        paper_db_path=paper_db_path,
    )

    latest_cycle_started_at = None
    if paper_activity.get("latest_cycle"):
        latest_cycle_started_at = paper_activity["latest_cycle"].get("started_at")
    last_updated = _latest_timestamp(
        collection.get("latest_snapshot_created_at"),
        collection.get("latest_public_capture_created_at"),
        latest_cycle_started_at,
        paper_activity.get("latest_decision_audit_at"),
    )
    freshness = _freshness_snapshot(collection.get("latest_public_capture_created_at") or last_updated)

    warnings = [*collection_warnings, *paper_warnings]
    if collection["excluded_empty_public_capture_rows"] > 0:
        warnings.append(
            {
                "code": "excluded_empty_public_capture_rows",
                "severity": "warn",
                "message": (
                    f"{collection['excluded_empty_public_capture_rows']} public_capture row(s) "
                    "were excluded because markets_json was empty."
                ),
            }
        )
    if collection["non_empty_public_capture_rows"] < 10:
        warnings.append(
            {
                "code": "sparse_clean_corpus",
                "severity": "warn",
                "message": (
                    f"Only {collection['non_empty_public_capture_rows']} non-empty clean public_capture "
                    "row(s) exist; Gate A still has a sparse corpus."
                ),
            }
        )
    if freshness["stale"]:
        warnings.append(
            {
                "code": "stale_public_capture",
                "severity": "warn",
                "message": "Latest public_capture data is stale relative to the operator freshness window.",
            }
        )
    if truth_plan.get("selection_source") != "public_capture":
        warnings.append(
            {
                "code": "fallback_in_use",
                "severity": "warn",
                "message": "Legacy fallback corpus would be used because clean public_capture rows are unavailable.",
            }
        )
    contradictions: list[str] = []
    actionable_subset = gate_a["actionable_subset"]["settled_city_date_pairs"] > 0
    if gate_a["classification"] == "READY" and not actionable_subset:
        contradictions.append("Gate A is marked READY without an actionable settled subset.")
    if gate_a["classification"] != "READY" and actionable_subset:
        contradictions.append("Gate A is blocked even though an actionable settled subset exists.")
    if contradictions:
        warnings.append(
            {
                "code": "gate_status_contradiction",
                "severity": "critical",
                "message": " ".join(contradictions),
            }
        )

    if any(item["severity"] == "critical" for item in warnings):
        overall_status = "BLOCKED"
    elif gate_a["classification"] == "READY":
        overall_status = "READY"
    elif truth_plan["eligible_pair_count"] > 0:
        overall_status = "WAITING_FOR_TRUTH_POPULATION"
    elif collection["non_empty_public_capture_rows"] == 0:
        overall_status = "WAITING_FOR_CLEAN_CORPUS"
    else:
        overall_status = "WAITING_FOR_SETTLEMENT_TIME"

    next_operator_command = "python3 scripts/populate_gatea_truth.py --write --json"
    if gate_a["classification"] == "READY":
        one_line_explanation = (
            "Clean public_capture data has a settled subset and Gate A can advance to manual audit."
        )
        exact_next_event = gate_a["next_allowed_step"]
    elif truth_plan["eligible_pair_count"] > 0:
        one_line_explanation = (
            "At least one clean city/date pair is mature, but settlement truth still needs to be populated."
        )
        exact_next_event = f"Run `{next_operator_command}` to write settlement truth for matured clean pairs."
    elif collection["non_empty_public_capture_rows"] == 0:
        one_line_explanation = (
            "The collector is still waiting for the first non-empty public_capture snapshot."
        )
        exact_next_event = (
            "Wait for a non-empty public_capture row, then rerun the Gate A diagnostic before writing truth."
        )
    else:
        one_line_explanation = (
            "The collector has clean public data, but every clean target date is still at or after today UTC."
        )
        exact_next_event = (
            "Wait until at least one clean public_capture target_date is earlier than today UTC, "
            f"then run `{next_operator_command}`."
        )

    gate_pipeline = {
        "gate_minus_1_status": gate_minus_1["classification"],
        "gate_minus_1_reasons": gate_minus_1["reasons"],
        "gate_a_status": gate_a["classification"],
        "settlement_cache_rows": gate_a["settlement_status"]["settlement_cache_rows"],
        "classified_decision_count": gate_a["decision_status"]["settled_decision_rows"],
        "total_decision_count": gate_a["decision_status"]["decision_rows"],
        "actionable_settled_subset_exists": actionable_subset,
        "actionable_settled_pairs": gate_a["actionable_subset"]["pairs"],
        "plain_english_status": gate_a["current_blocker"] or "Gate A is ready for inspection.",
    }

    truth_settlement = {
        "maturity_rule": "A clean pair is mature only when target_date is earlier than today UTC.",
        "selection_source": truth_plan["selection_source"],
        "candidate_pair_count": truth_plan["candidate_pair_count"],
        "eligible_pair_count": truth_plan["eligible_pair_count"],
        "missing_pair_count": truth_plan["missing_pair_count"],
        "existing_settlement_pair_count": truth_plan["existing_settlement_pair_count"],
        "any_clean_pair_mature": truth_plan["eligible_pair_count"] > 0,
        "settlement_truth_exists": gate_a["settlement_status"]["settled_rows"] > 0,
        "exact_next_event": exact_next_event,
    }

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "hero": {
            "current_phase": gate_a["phase"],
            "overall_status": overall_status,
            "current_blocker": gate_a["current_blocker"],
            "next_allowed_step": gate_a["next_allowed_step"],
            "last_updated": last_updated,
            "one_line_explanation": one_line_explanation,
        },
        "collection_corpus": collection,
        "gate_pipeline": gate_pipeline,
        "recent_activity": {
            "latest_snapshot_at": collection["latest_snapshot_created_at"],
            "latest_public_capture_snapshot": {
                "cycle_number": collection["latest_public_capture_cycle"],
                "created_at": collection["latest_public_capture_created_at"],
                "market_count": collection["latest_public_capture_market_count"],
            },
            "latest_paper_cycle": paper_activity.get("latest_cycle"),
            "latest_decision_audit_at": paper_activity.get("latest_decision_audit_at"),
            "freshness": freshness,
            "city_date_coverage_summary": collection["city_date_coverage_summary"],
        },
        "truth_settlement": truth_settlement,
        "warnings": warnings,
        "secondary_details": {
            "clean_corpus_rule": gate_a["clean_corpus_rule"],
            "gate_minus_1": gate_minus_1,
            "gate_a": gate_a,
            "truth_population_plan": truth_plan,
        },
    }


# --------------------------------------------------------------------------- #
# Tab 1: Live / Paper Trading
# --------------------------------------------------------------------------- #


@app.route("/api/decisions")
def decisions():
    """Recent non-shadow decision candidates for a cockpit-style table.

    Uses persisted predictions as the source of truth so the dashboard only shows
    data the bot actually computed and stored.
    """
    limit = int(request.args.get("limit", 50))
    bankroll_row = _one("SELECT bankroll FROM portfolio WHERE id=1")
    bankroll = float(bankroll_row.get("bankroll") or PARAMS.base_bankroll)
    rows = _rows(
        """SELECT p.ticker as contract,
                  p.ticker,
                  p.city,
                  p.target_date,
                  COALESCE(m.exchange, 'kalshi') as exchange,
                  p.strategy_name,
                  p.fair_value as fair_prob,
                  p.market_price,
                  p.executable_price,
                  p.edge,
                  p.executable_edge,
                  p.confidence,
                  p.consensus_f,
                  p.agreement,
                  p.n_models,
                  p.created_at
           FROM predictions p
           LEFT JOIN markets m ON m.id = p.market_id
           WHERE p.is_shadow = 0
           ORDER BY p.created_at DESC
           LIMIT ?""",
        (limit,),
    )
    for row in rows:
        exe_edge = row.get("executable_edge")
        edge = exe_edge if exe_edge is not None else row.get("edge")
        edge = float(edge or 0.0)
        conf = float(row.get("confidence") or 0.0)
        row["recommended_action"] = "BUY" if edge > 0 else "HOLD"
        row["suggested_usd"] = round(max(0.0, bankroll * min(edge, PARAMS.max_kelly_fraction) * max(conf, 0.25)), 2)
        row["freshness_minutes"] = _one(
            "SELECT ROUND((julianday('now') - julianday(?)) * 24 * 60, 1) as mins",
            (row.get("created_at"),),
        ).get("mins")
        mins = float(row.get("freshness_minutes") or 0.0)
        row["stale"] = mins > 30.0
        row["edge_bucket"] = "high" if edge >= 0.10 else ("medium" if edge >= 0.05 else "low")
    return jsonify(rows)


@app.route("/api/truth_metrics")
def truth_metrics():
    """Summary truthfulness metrics for dashboard trust panels."""
    overall = _one(
        """SELECT
               COUNT(*) as resolved_predictions,
               AVG(brier_score) as avg_brier,
               AVG(CASE WHEN brier_score IS NOT NULL THEN fair_value END) as avg_forecast_prob,
               AVG(CASE WHEN brier_score IS NOT NULL THEN outcome END) as avg_outcome
           FROM predictions
           WHERE brier_score IS NOT NULL"""
    )
    _cutoff_30d = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    recent = _one(
        """SELECT
               COUNT(*) as resolved_predictions_30d,
               AVG(brier_score) as avg_brier_30d
           FROM predictions
           WHERE brier_score IS NOT NULL
             AND created_at > ?""",
        (_cutoff_30d,),
    )
    by_strategy = _rows(
        """SELECT strategy_name,
                  COUNT(*) as n,
                  AVG(brier_score) as avg_brier,
                  AVG(CASE WHEN realized_pnl IS NOT NULL THEN realized_pnl END) as avg_realized_pnl
           FROM predictions
           WHERE brier_score IS NOT NULL
           GROUP BY strategy_name
           ORDER BY avg_brier ASC, n DESC"""
    )
    by_model = _rows(
        """SELECT f.model_name,
                  COUNT(*) as n_obs,
                  AVG(f.predicted_high_f - s.actual_high_f) as bias_f,
                  AVG(ABS(f.predicted_high_f - s.actual_high_f)) as mae_f,
                  MAX(f.fetched_at) as last_fetched_at
           FROM forecasts f
           JOIN settlement_cache s
             ON s.city = f.city AND s.target_date = f.target_date
           GROUP BY f.model_name
           HAVING COUNT(*) >= 1
           ORDER BY mae_f ASC, n_obs DESC"""
    )
    payload = {**overall, **recent, "by_strategy": by_strategy, "by_model": by_model}
    return jsonify(payload)




@app.route("/api/truth")
def truth():
    """Compact truth center payload for dashboard badges and summaries."""
    payload = truth_metrics().get_json()  # type: ignore[attr-defined]
    return jsonify({
        "overall_brier": payload.get("avg_brier"),
        "overall_brier_30d": payload.get("avg_brier_30d"),
        "resolved_predictions": payload.get("resolved_predictions", 0),
        "models": payload.get("by_model", []),
        "strategies": payload.get("by_strategy", []),
        "last_settlement_badge": "NWS confirmed ✓" if payload.get("resolved_predictions", 0) else "No settlements yet",
    })




@app.route("/api/operator_brief")
def operator_brief():
    decisions_payload = decisions().get_json()  # type: ignore[attr-defined]
    truth_payload = truth().get_json()  # type: ignore[attr-defined]
    risk_payload = portfolio_risk().get_json()  # type: ignore[attr-defined]
    source_payload = source_health().get_json()  # type: ignore[attr-defined]
    open_positions = _one("SELECT COUNT(*) as n, COALESCE(SUM(size_usd),0) as exposure FROM positions WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')")
    top_decision = decisions_payload[0] if decisions_payload else None
    # Read stale_forecast_hours from most recent cycle params_snapshot so paper-mode
    # overrides (e.g. 48.0) are reflected correctly rather than the global PARAMS default.
    _stale_hours = PARAMS.stale_forecast_hours  # fallback
    try:
        import json as _json
        _row = _one("SELECT params_snapshot FROM cycle_ledger ORDER BY started_at DESC LIMIT 1")
        if _row and _row.get("params_snapshot"):
            _snap = _json.loads(_row["params_snapshot"])
            _stale_hours = float(_snap.get("stale_forecast_hours", _stale_hours))
    except Exception:
        pass
    stale_sources = [s for s in source_payload if (s.get('hours_since_fetch') or 0) > _stale_hours]
    return jsonify({
        "top_decision": top_decision,
        "open_positions": open_positions.get("n", 0),
        "open_exposure_usd": open_positions.get("exposure", 0.0),
        "overall_brier": truth_payload.get("overall_brier"),
        "overall_brier_30d": truth_payload.get("overall_brier_30d"),
        "var95_pct": risk_payload.get("var95_pct"),
        "stale_sources": len(stale_sources),
        "stale_source_models": [s.get("model_name") for s in stale_sources],
    })


@app.route("/api/operator_dashboard")
def operator_dashboard():
    return jsonify(_operator_dashboard_payload())


@app.route("/api/refresh", methods=["POST", "GET"])
def refresh():
    """Simple polling-friendly endpoint for dashboards.

    Current UI is static/poll based, so this acts as a cheap heartbeat/refresh hook
    without introducing websockets yet.
    """
    return jsonify({"ok": True, "last_cycle": _LAST_CYCLE})


@app.route("/api/autoresearch_status")
def autoresearch_status():
    with _db() as c:
        return jsonify(recent_autoresearch_summary(c))
@app.route("/api/source_health")
def source_health():
    """Status of stored forecast sources and freshness."""
    return jsonify(_rows(
        """SELECT model_name,
                  COUNT(*) as forecasts,
                  MAX(fetched_at) as last_fetched_at,
                  MAX(publish_time) as last_publish_time,
                  ROUND((julianday('now') - julianday(MAX(fetched_at))) * 24, 2) as hours_since_fetch,
                  MAX(source_url) as source_url
           FROM forecasts
           GROUP BY model_name
           ORDER BY last_fetched_at DESC"""
    ))


@app.route("/api/market_explorer")
def market_explorer():
    """Browse stored open weather markets across exchanges."""
    limit = request.args.get('limit', 500, type=int)
    exchange = request.args.get("exchange", "")
    city = request.args.get("city", "")
    q = request.args.get("q", "")
    where = ["1=1"]
    params: list = []
    if exchange:
        where.append("exchange = ?")
        params.append(exchange)
    if city:
        where.append("city = ?")
        params.append(city)
    if q:
        where.append("(ticker LIKE ? OR city LIKE ? OR market_type LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like])
    params.append(limit)
    return jsonify(_rows(
        f"""SELECT id, ticker, city, target_date, market_type, low_f, high_f, nws_station, exchange, status, updated_at
            FROM markets
            WHERE {' AND '.join(where)}
            ORDER BY CASE WHEN status='open' THEN 0 ELSE 1 END, target_date DESC, ticker
            LIMIT ?""",
        tuple(params),
    ))



@app.route("/api/revision_audit")
def revision_audit():
    """Timestamp-doctrine audit trail for revision-sensitive decisions."""
    limit = int(request.args.get("limit", 50))
    return jsonify(_rows(
        """SELECT strategy_name, ticker, city, target_date,
                  provider_publish_time, model_run_time, bot_fetch_time,
                  parse_to_signal_time, market_snapshot_time, order_sent_time,
                  fill_received_time, revision_confirmed, revision_delta_f, created_at
           FROM decision_audit
           WHERE revision_delta_f IS NOT NULL OR revision_confirmed = 1
           ORDER BY created_at DESC
           LIMIT ?""",
        (limit,)
    ))



@app.route("/api/calibration_segments")
def calibration_segments():
    return jsonify(_rows(
        """SELECT segment_kind, segment_value, trade_count, avg_brier, avg_outcome, avg_prediction, computed_at
           FROM calibration_segments
           ORDER BY segment_kind, trade_count DESC, segment_value"""
    ))



@app.route("/api/portfolio_risk")
def portfolio_risk():
    positions = _rows(
        """SELECT city, size_usd, side, market_type FROM positions
           WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"""
    )
    portfolio = _one("SELECT bankroll FROM portfolio WHERE id=1")
    bankroll = float(portfolio.get("bankroll") or 0.0)
    var95 = estimate_portfolio_var95(positions, bankroll, None, PARAMS)
    return jsonify({
        "bankroll": bankroll,
        "var95_usd": var95,
        "var95_pct": (var95 / bankroll) if bankroll > 0 else 0.0,
        "limit_pct": PARAMS.max_portfolio_var95_pct,
        "open_positions": len(positions),
    })

@app.route("/api/portfolio")
def portfolio():
    return jsonify(_one("SELECT * FROM portfolio WHERE id=1"))


@app.route("/api/positions")
def positions():
    status = request.args.get("status", "open")
    limit = int(request.args.get("limit", 50))
    if status == "open":
        where = """WHERE status NOT IN
            ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"""
    elif status == "closed":
        where = """WHERE status IN
            ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"""
    else:
        where = ""
    return jsonify(_rows(
        f"SELECT * FROM positions {where} ORDER BY opened_at DESC LIMIT ?",
        (limit,)
    ))


@app.route("/api/daily_pnl")
def daily_pnl():
    """Daily PnL history with running cumulative total."""
    return jsonify(_rows(
        """SELECT
               date,
               realized_pnl,
               num_trades,
               num_wins,
               CASE WHEN num_trades > 0
                    THEN ROUND(num_wins * 1.0 / num_trades, 3)
                    ELSE NULL END as win_rate,
               SUM(realized_pnl) OVER (ORDER BY date ROWS UNBOUNDED PRECEDING)
                    as cumulative_pnl
           FROM daily_pnl
           ORDER BY date DESC
           LIMIT 90"""
    ))


@app.route("/api/trades/recent")
def recent_trades():
    limit = int(request.args.get("limit", 50))
    return jsonify(_rows(
        """SELECT p.*, pos.status, pos.realized_pnl as pos_pnl
           FROM predictions p
           LEFT JOIN positions pos ON pos.ticker = p.ticker
             AND pos.strategy_name = p.strategy_name
           WHERE p.is_shadow = 0
           ORDER BY p.created_at DESC
           LIMIT ?""",
        (limit,)
    ))


@app.route("/api/allocations")
def allocations():
    return jsonify(_rows(
        """SELECT strategy_name,
                  COUNT(*) as open_positions,
                  SUM(size_usd) as total_exposure
           FROM positions
           WHERE status NOT IN
               ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')
           GROUP BY strategy_name"""
    ))


@app.route("/api/cluster_exposure")
def cluster_exposure():
    return jsonify(_rows(
        """SELECT city,
                  COUNT(*) as open_positions,
                  SUM(size_usd) as exposure_usd
           FROM positions
           WHERE status NOT IN
               ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')
           GROUP BY city
           ORDER BY exposure_usd DESC"""
    ))


# --------------------------------------------------------------------------- #
# Tab 2: Strategy Performance
# --------------------------------------------------------------------------- #

@app.route("/api/strategy_metrics")
def strategy_metrics():
    return jsonify(_rows(
        """SELECT * FROM strategy_metrics
           ORDER BY computed_at DESC"""
    ))


@app.route("/api/strategy_performance")
def strategy_performance():
    # positions table has no is_shadow column — group by strategy_name only
    return jsonify(_rows(
        """SELECT
               strategy_name,
               COUNT(*) as trade_count,
               SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) * 1.0 / COUNT(*) as win_rate,
               SUM(realized_pnl) as total_pnl,
               AVG(realized_pnl) as avg_pnl,
               AVG(hold_time_hours) as avg_hold_hours,
               AVG(max_favorable_excursion) as avg_mfe,
               AVG(max_adverse_excursion) as avg_mae
           FROM positions
           WHERE realized_pnl IS NOT NULL
           GROUP BY strategy_name
           ORDER BY total_pnl DESC"""
    ))


@app.route("/api/brier_trend")
def brier_trend():
    strategy = request.args.get("strategy", "")
    where = "WHERE brier_score IS NOT NULL"
    params: tuple = ()
    if strategy:
        where += " AND strategy_name=?"
        params = (strategy,)
    return jsonify(_rows(
        f"""SELECT strategy_name,
                   DATE(created_at) as date,
                   AVG(brier_score) as avg_brier,
                   COUNT(*) as n
            FROM predictions
            {where}
            GROUP BY strategy_name, DATE(created_at)
            ORDER BY date""",
        params
    ))


@app.route("/api/mfe_mae")
def mfe_mae():
    strategy = request.args.get("strategy", "")
    where = "WHERE max_favorable_excursion IS NOT NULL AND max_adverse_excursion IS NOT NULL"
    params: tuple = ()
    if strategy:
        where += " AND strategy_name=?"
        params = (strategy,)
    return jsonify(_rows(
        f"""SELECT strategy_name, max_favorable_excursion as mfe,
                   max_adverse_excursion as mae, realized_pnl, city
            FROM positions {where}
            ORDER BY opened_at DESC LIMIT 500""",
        params
    ))


# --------------------------------------------------------------------------- #
# Tab 3: Autoresearch
# --------------------------------------------------------------------------- #

@app.route("/api/experiments")
def experiments():
    limit = int(request.args.get("limit", 50))
    return jsonify(_rows(
        """SELECT id, description, baseline_brier, candidate_brier,
                  improvement_pct, trade_count, status, created_at, completed_at
           FROM experiments
           ORDER BY created_at DESC
           LIMIT ?""",
        (limit,)
    ))


@app.route("/api/variable_importance")
def variable_importance():
    """
    Query sweep experiments and return PnL range per parameter, sorted by impact.
    Sweep experiments are stored with description "sweep:{param}={value}".
    """
    import json as _json
    rows = _rows(
        """SELECT description, params_json
           FROM experiments
           WHERE description LIKE 'sweep:%' AND status = 'completed'"""
    )
    # Aggregate: {param_name: {"pnl_values": [...], "best_val": ..., "best_pnl": ...}}
    param_data: dict[str, dict] = {}
    for row in rows:
        desc = row.get("description", "")
        params_json = row.get("params_json", "{}")
        try:
            pdata = _json.loads(params_json)
        except Exception:
            continue
        # Parse "sweep:base_std_f=5.000" to get param name
        if not desc.startswith("sweep:"):
            continue
        rest = desc[len("sweep:"):]
        if "=" not in rest:
            continue
        param_name = rest.split("=")[0]
        pnl = float(pdata.get("_result_pnl", 0.0))
        val = float(pdata.get(param_name, 0.0))
        if param_name not in param_data:
            param_data[param_name] = {"pnl_values": [], "vals": [], "best_val": None, "best_pnl": float("-inf")}
        param_data[param_name]["pnl_values"].append(pnl)
        param_data[param_name]["vals"].append(val)
        if pnl > param_data[param_name]["best_pnl"]:
            param_data[param_name]["best_pnl"] = pnl
            param_data[param_name]["best_val"] = val

    result = []
    for param_name, data in param_data.items():
        pnl_range = max(data["pnl_values"]) - min(data["pnl_values"]) if data["pnl_values"] else 0.0
        result.append({
            "param": param_name,
            "pnl_range": round(pnl_range, 2),
            "best_val": data["best_val"],
            "best_pnl": round(data["best_pnl"], 2),
            "n_sweep_points": len(data["pnl_values"]),
        })
    result.sort(key=lambda x: x["pnl_range"], reverse=True)
    return jsonify(result)


@app.route("/api/experiments/<exp_id>")
def experiment_detail(exp_id: str):
    return jsonify(_one(
        "SELECT * FROM experiments WHERE id=?", (exp_id,)
    ))


@app.route("/api/promotion_candidates")
def promotion_candidates():
    return jsonify(_rows(
        """SELECT * FROM strategy_metrics
           WHERE score > 75 AND is_live = 0
           ORDER BY score DESC"""
    ))


# --------------------------------------------------------------------------- #
# Tab 4: Forecast Quality
# --------------------------------------------------------------------------- #

@app.route("/api/forecast_bias")
def forecast_bias():
    return jsonify(_rows(
        """SELECT f.city, f.model_name,
                  COUNT(*) as n_obs,
                  AVG(f.predicted_high_f - s.actual_high_f) as bias_f,
                  AVG(ABS(f.predicted_high_f - s.actual_high_f)) as mae_f
           FROM forecasts f
           JOIN settlement_cache s
             ON s.city = f.city AND s.target_date = f.target_date
           WHERE f.predicted_high_f IS NOT NULL
             AND s.actual_high_f IS NOT NULL
           GROUP BY f.city, f.model_name
           HAVING COUNT(*) >= 5
           ORDER BY f.city, mae_f DESC"""
    ))


@app.route("/api/settlement_vs_forecast")
def settlement_vs_forecast():
    city = request.args.get("city", "")
    where = ""
    params: tuple = ()
    if city:
        where = "WHERE f.city=?"
        params = (city,)
    return jsonify(_rows(
        f"""SELECT f.city, f.model_name, f.target_date,
                   f.predicted_high_f, s.actual_high_f,
                   f.predicted_high_f - s.actual_high_f as residual
            FROM forecasts f
            JOIN settlement_cache s
              ON s.city = f.city AND s.target_date = f.target_date
            {where}
            ORDER BY f.target_date DESC
            LIMIT 200""",
        params
    ))


@app.route("/api/model_agreement")
def model_agreement():
    return jsonify(_rows(
        """SELECT city, target_date,
                  COUNT(DISTINCT model_name) as n_models,
                  AVG(predicted_high_f) as mean_high_f,
                  MAX(predicted_high_f) - MIN(predicted_high_f) as spread_f
           FROM forecasts
           GROUP BY city, target_date
           ORDER BY target_date DESC, city
           LIMIT 100"""
    ))


# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Last-cycle panel + quick-stats
# --------------------------------------------------------------------------- #

@app.route("/api/last_cycle")
def last_cycle():
    return jsonify(_LAST_CYCLE)


@app.route("/api/last_cycle", methods=["POST"])
def update_last_cycle():
    global _LAST_CYCLE
    _LAST_CYCLE = request.get_json(force=True) or {}
    return jsonify({"status": "ok"})


@app.route("/api/quick_stats")
def quick_stats():
    _cutoff_30d = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    row = _one("""
        SELECT
            p.bankroll,
            p.total_pnl,
            (SELECT COUNT(*) FROM positions WHERE status NOT IN
                ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')
            ) as open_positions,
            (SELECT COUNT(*) FROM positions WHERE DATE(opened_at) = DATE('now')
            ) as trades_today,
            (SELECT COALESCE(SUM(realized_pnl), 0) FROM positions
             WHERE DATE(closed_at) = DATE('now') AND realized_pnl IS NOT NULL
            ) as daily_pnl,
            (SELECT ROUND(AVG(CASE WHEN realized_pnl > 0 THEN 1.0 ELSE 0.0 END) * 100, 1)
             FROM positions WHERE realized_pnl IS NOT NULL
               AND closed_at > ?
            ) as win_rate_30d,
            (SELECT COUNT(*) FROM positions WHERE realized_pnl IS NOT NULL
            ) as closed_positions,
            (SELECT COUNT(*) FROM positions WHERE realized_pnl > 0
            ) as winning_positions,
            (SELECT COALESCE(SUM(realized_pnl), 0) FROM positions
             WHERE realized_pnl IS NOT NULL
            ) as realized_pnl,
            (SELECT COUNT(*) FROM experiments
            ) as experiments_run
        FROM portfolio p WHERE p.id = 1
    """, (_cutoff_30d,))
    row["last_cycle"] = _LAST_CYCLE
    # Derived win_rate for backward compat
    closed = row.get("closed_positions") or 0
    winning = row.get("winning_positions") or 0
    row["win_rate"] = round(winning / closed, 3) if closed else None
    return jsonify(row)


# --------------------------------------------------------------------------- #
# Autoresearch trigger
# --------------------------------------------------------------------------- #

@app.route("/api/autoresearch/run", methods=["POST"])
def run_autoresearch():
    """Trigger one autoresearch experiment cycle from the dashboard."""
    try:
        from research.autoresearch import ExperimentRegistry
        from research.calibrator import _build_trade_log
        with _db() as conn:
            trade_log = _build_trade_log(conn)
            if len(trade_log) < 6:
                return jsonify({
                    "error": f"Not enough resolved trades ({len(trade_log)}) to run experiments"
                }), 400
            registry = ExperimentRegistry(conn, n_windows=5)
            result = registry.run_cycle(trade_log)
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# --------------------------------------------------------------------------- #
# Signal reasoning — why the bot computed a given fair value
# --------------------------------------------------------------------------- #

@app.route("/api/signal_reasoning")
def signal_reasoning():
    import json as _json
    ticker = request.args.get("ticker", "")
    target_date = request.args.get("target_date", "")
    city = request.args.get("city", "")

    # Most-recent forecast per model in last 24h
    _cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    raw_models = _rows(
        """SELECT model_name, predicted_high_f, fetched_at, ensemble_members_json
           FROM forecasts
           WHERE city=? AND target_date=?
             AND fetched_at > ?
           ORDER BY model_name, fetched_at DESC""",
        (city, target_date, _cutoff_24h),
    )
    seen: dict = {}
    for m in raw_models:
        if m["model_name"] not in seen:
            seen[m["model_name"]] = m
    models = list(seen.values())

    ensemble_count = 0
    for m in models:
        emj = m.pop("ensemble_members_json", None)
        if emj:
            try:
                members = _json.loads(emj)
                if isinstance(members, list):
                    ensemble_count = max(ensemble_count, len(members))
            except Exception:
                pass

    temps = [m["predicted_high_f"] for m in models if m.get("predicted_high_f") is not None]
    consensus_f = sum(temps) / len(temps) if temps else None

    # Threshold from markets table
    market = _one("SELECT high_f, low_f FROM markets WHERE ticker=?", (ticker,))
    threshold_f = market.get("high_f") or market.get("low_f")
    threshold_distance_f = (
        abs(consensus_f - threshold_f) if (consensus_f is not None and threshold_f is not None) else None
    )

    # Latest prediction for fair_value
    pred = _one(
        """SELECT fair_value FROM predictions
           WHERE ticker=? AND target_date=?
           ORDER BY created_at DESC LIMIT 1""",
        (ticker, target_date),
    )

    # Lead hours via lifecycle helper
    try:
        from execution.lifecycle import _hours_to_settlement
        lead_hours = _hours_to_settlement(target_date, city)
    except Exception:
        lead_hours = None

    # Dynamic std
    try:
        from core.forecaster import dynamic_std_f
        model_spread = (max(temps) - min(temps)) if len(temps) > 1 else 0.0
        dstd = dynamic_std_f(city, target_date, model_spread, lead_hours or 24.0, PARAMS.base_std_f)
    except Exception:
        dstd = None

    # Historical bias per model for this city
    bias_corrections = _rows(
        """SELECT f.model_name,
                  ROUND(AVG(f.predicted_high_f - s.actual_high_f), 3) as bias_f,
                  COUNT(*) as n_obs
           FROM forecasts f
           JOIN settlement_cache s ON s.city = f.city AND s.target_date = f.target_date
           WHERE f.city = ?
           GROUP BY f.model_name
           HAVING COUNT(*) >= 1""",
        (city,),
    )

    return jsonify({
        "models": models,
        "consensus_f": round(consensus_f, 2) if consensus_f is not None else None,
        "ensemble_count": ensemble_count,
        "threshold_f": threshold_f,
        "threshold_distance_f": round(threshold_distance_f, 2) if threshold_distance_f is not None else None,
        "lead_hours": round(lead_hours, 1) if lead_hours is not None else None,
        "dynamic_std_f": round(dstd, 2) if dstd is not None else None,
        "fair_value": pred.get("fair_value"),
        "bias_corrections": bias_corrections,
    })


# --------------------------------------------------------------------------- #
# Cycle summary — funnel of last cycle with filter reasons
# --------------------------------------------------------------------------- #

@app.route("/api/cycle_summary")
def cycle_summary():
    lc = _LAST_CYCLE
    _cutoff_2h = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    shadow_db = _one(
        "SELECT COUNT(*) as n FROM predictions WHERE is_shadow=1 AND created_at > ?",
        (_cutoff_2h,),
    ).get("n", 0)
    return jsonify({
        "markets_scanned": lc.get("markets_scanned") or lc.get("markets_fetched"),
        "forecasts_loaded": lc.get("forecasts_loaded"),
        "signals_generated": lc.get("signals_generated"),
        "signals_executable": lc.get("signals_executable"),
        "signals_filtered": lc.get("signals_filtered"),
        "signals_shadow": lc.get("signals_shadow") or shadow_db,
        "executed": lc.get("executed"),
        "filter_reasons": lc.get("filter_reasons", {}),
        "cycle_at": lc.get("cycle_at"),
    })


# --------------------------------------------------------------------------- #
# Position health — exit proximity and unrealized PnL for open positions
# --------------------------------------------------------------------------- #

@app.route("/api/position_health")
def position_health():
    try:
        from execution.lifecycle import _hours_to_settlement
    except Exception:
        def _hours_to_settlement(td, city=""):  # type: ignore[misc]
            return None

    open_positions = _rows(
        """SELECT id, ticker, city, target_date, side, entry_price, current_price, size_usd
           FROM positions
           WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')""",
    )
    result = []
    for pos in open_positions:
        city = pos.get("city", "")
        target_date = pos.get("target_date", "")
        side = pos.get("side", "YES")
        entry_price = float(pos.get("entry_price") or 0)
        current_price = float(pos.get("current_price") or entry_price)
        size_usd = float(pos.get("size_usd") or 0)

        hours_left = _hours_to_settlement(target_date, city)

        from dashboard.mtm_helpers import raw_mark_pnl as _raw_mark_pnl_ph
        unreal_pnl = _raw_mark_pnl_ph(pos, current_price)
        unreal_pnl_pct = (unreal_pnl / size_usd * 100) if size_usd > 0 else 0.0

        # Price distance for convergence label (not PnL — just how far price moved from entry)
        _cp, _ep = current_price, entry_price
        price_gap = abs(_cp - _ep)
        convergence = "close" if price_gap > 0.10 else ("near" if price_gap > 0.05 else "far")

        if hours_left is None:
            pre_settle = "unknown"
        elif hours_left < 4:
            pre_settle = f"{hours_left:.1f}h"
        elif hours_left < 12:
            pre_settle = "approaching"
        else:
            pre_settle = "safe"

        stale_row = _one(
            "SELECT MAX(fetched_at) as lf FROM forecasts WHERE city=? AND target_date=?",
            (city, target_date),
        )
        last_fetch = stale_row.get("lf")
        stale_hours = (
            _one("SELECT ROUND((julianday('now') - julianday(?)) * 24, 1) as h", (last_fetch,)).get("h")
            if last_fetch
            else None
        )
        # Read the strategy stale threshold dynamically from the most recent cycle params
        _strategy_stale_hours = PARAMS.stale_forecast_hours  # fallback to module default
        try:
            _snap = _one("SELECT params_json FROM cycle_ledger ORDER BY id DESC LIMIT 1")
            if _snap and _snap.get("params_json"):
                import json as _json2
                _params_dict = _json2.loads(_snap["params_json"])
                _strategy_stale_hours = float(_params_dict.get("stale_forecast_hours", _strategy_stale_hours))
        except Exception:
            pass

        # Dashboard informational thresholds (separate concept from strategy force-exit)
        DASHBOARD_AGING_HOURS = 3.0
        DASHBOARD_STALE_HOURS = 6.0

        if stale_hours is None:
            stale_dashboard_status = "no data"
            stale_strategy_status = "no data"
        else:
            # Dashboard informational status (operator attention)
            if stale_hours > DASHBOARD_STALE_HOURS:
                stale_dashboard_status = f"stale ({stale_hours:.1f}h)"
            elif stale_hours > DASHBOARD_AGING_HOURS:
                stale_dashboard_status = "aging"
            else:
                stale_dashboard_status = "ok"

            # Strategy status (will the bot force-exit?)
            if stale_hours > _strategy_stale_hours:
                stale_strategy_status = f"strategy_stale (>{_strategy_stale_hours:.0f}h)"
            else:
                stale_strategy_status = "ok"

        result.append({
            "id": pos["id"],
            "ticker": pos.get("ticker"),
            "hours_to_settlement": round(hours_left, 1) if hours_left is not None else None,
            "unrealized_pnl": round(unreal_pnl, 2),
            "unrealized_pnl_pct": round(unreal_pnl_pct, 1),
            "exit_proximity": {
                "convergence": convergence,
                "pre_settlement": pre_settle,
                "stale_forecast": stale_dashboard_status,
                "stale_dashboard_status": stale_dashboard_status,
                "stale_strategy_status": stale_strategy_status,
            },
            "_thresholds_used": {
                "dashboard_aging": DASHBOARD_AGING_HOURS,
                "dashboard_stale": DASHBOARD_STALE_HOURS,
                "strategy_stale": _strategy_stale_hours,
            },
        })
    return jsonify(result)


# --------------------------------------------------------------------------- #
# Honest MTM endpoint — raw mark + net liquidation side by side
# --------------------------------------------------------------------------- #

@app.route("/api/positions_honest_mtm")
def positions_honest_mtm():
    """
    Returns each open position with BOTH raw_mark_pnl and net_liquidation_pnl.

    raw_mark_pnl     — optimistic mid-market mark, ignores exit costs
    net_liquidation_pnl — honest value after slippage and fees via get_exit_price()

    The existing /api/positions endpoint is unchanged for backward compatibility.
    """
    from dashboard.mtm_helpers import raw_mark_pnl as _raw_mark_pnl, net_liquidation_pnl as _net_liq_pnl

    open_positions = _rows(
        """SELECT id, ticker, city, target_date, side, entry_price, current_price,
                  size_usd, exchange, status
           FROM positions
           WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')""",
    )
    result = []
    for pos in open_positions:
        cp = pos.get("current_price")
        entry = float(pos.get("entry_price") or 0)
        current_price = float(cp) if cp is not None else entry

        raw_pnl = _raw_mark_pnl(pos, current_price)
        net_pnl = _net_liq_pnl(pos, current_price)

        result.append({
            "id": pos["id"],
            "ticker": pos.get("ticker"),
            "city": pos.get("city"),
            "target_date": pos.get("target_date"),
            "side": pos.get("side"),
            "entry_price": entry,
            "current_price": current_price,
            "size_usd": float(pos.get("size_usd") or 0),
            "exchange": pos.get("exchange", "polymarket"),
            "status": pos.get("status"),
            "raw_mark_pnl": round(raw_pnl, 4),
            "net_liquidation_pnl": round(net_pnl, 4),
            "honest_minus_raw": round(net_pnl - raw_pnl, 4),
        })
    return jsonify(result)


# --------------------------------------------------------------------------- #
# Active summary — today's activity for status bar
# --------------------------------------------------------------------------- #

@app.route("/api/active_summary")
def active_summary():
    """Today's cycle activity and open-position snapshot for the status bar."""
    today = datetime.now(timezone.utc).date().isoformat()
    cycles = _one(
        "SELECT COUNT(*) as cycles_today, MAX(started_at) as last_cycle_at FROM cycle_ledger WHERE DATE(started_at)=?",
        (today,),
    )
    opened = _one(
        "SELECT COUNT(*) as opened_today FROM positions WHERE DATE(opened_at)=?",
        (today,),
    )
    closed = _one(
        """SELECT COUNT(*) as closed_today,
                  SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as wins_today,
                  SUM(CASE WHEN realized_pnl <= 0 THEN 1 ELSE 0 END) as losses_today
           FROM positions WHERE DATE(closed_at)=? AND realized_pnl IS NOT NULL""",
        (today,),
    )
    return jsonify({**cycles, **opened, **closed})


# --------------------------------------------------------------------------- #
# PnL split — pre vs post quarantine fence (2026-04-09)
# --------------------------------------------------------------------------- #

_FENCE_DATE = "2026-04-09T00:00:00"

@app.route("/api/pnl_split")
def pnl_split():
    pre = _one(
        """SELECT COUNT(*) as positions, COALESCE(SUM(realized_pnl), 0) as pnl
           FROM positions WHERE opened_at < ? AND realized_pnl IS NOT NULL""",
        (_FENCE_DATE,),
    )
    post_settled = _one(
        """SELECT COUNT(*) as positions, COALESCE(SUM(realized_pnl), 0) as pnl
           FROM positions WHERE opened_at >= ? AND realized_pnl IS NOT NULL""",
        (_FENCE_DATE,),
    )
    post_open = _one(
        """SELECT COUNT(*) as n
           FROM positions WHERE opened_at >= ?
             AND status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')""",
        (_FENCE_DATE,),
    )
    return jsonify({
        "fence_date": _FENCE_DATE,
        "pre_fence": {
            "positions": pre.get("positions", 0),
            "pnl": round(float(pre.get("pnl") or 0), 2),
        },
        "post_fence": {
            "settled_positions": post_settled.get("positions", 0),
            "pnl": round(float(post_settled.get("pnl") or 0), 2),
            "open_positions": post_open.get("n", 0),
        },
    })


# --------------------------------------------------------------------------- #
# Sidecars status
# --------------------------------------------------------------------------- #

@app.route("/api/sidecars_status")
def sidecars_status():
    sidecars = _rows(
        """SELECT name, stage, quarantine_start_at, crash_count, crash_free_cycles, updated_at
           FROM sidecar_stages ORDER BY name"""
    )
    for s in sidecars:
        name = s.get("name", "")
        sig = _one(
            "SELECT COUNT(*) as total, MAX(timestamp) as last_signal FROM signal_log WHERE strategy_name=?",
            (name,),
        )
        s["signals_total"] = sig.get("total", 0)
        s["last_signal"] = sig.get("last_signal")
        cf = _one(
            """SELECT COUNT(*) as n, COALESCE(SUM(realized_pnl), 0) as counterfactual_pnl
               FROM positions WHERE strategy_name=? AND realized_pnl IS NOT NULL""",
            (name,),
        )
        s["resolved_positions"] = cf.get("n", 0)
        s["counterfactual_pnl"] = round(float(cf.get("counterfactual_pnl") or 0), 2)
    return jsonify(sidecars)


# --------------------------------------------------------------------------- #
# PnL Timeseries — bucketed PnL + sparkline for dashboard card
# --------------------------------------------------------------------------- #

@app.route("/api/pnl_timeseries")
def pnl_timeseries():
    """PnL buckets (1h/6h/24h/7d/30d) from closed positions + daily sparkline."""
    now_utc = datetime.now(timezone.utc)

    def bucket_pnl(hours: float) -> dict:
        cutoff = (now_utc - timedelta(hours=hours)).isoformat()
        row = _one(
            """SELECT COALESCE(SUM(realized_pnl), 0) as pnl, COUNT(*) as n
               FROM positions
               WHERE closed_at >= ? AND realized_pnl IS NOT NULL""",
            (cutoff,),
        )
        return {"pnl": round(float(row.get("pnl") or 0), 2), "n": int(row.get("n") or 0)}

    # Sparkline: daily realized PnL, last 30 days, ascending
    sparkline = list(reversed(_rows(
        """SELECT date, ROUND(realized_pnl, 2) as pnl
           FROM daily_pnl ORDER BY date DESC LIMIT 30"""
    )))

    return jsonify({
        "1h":  bucket_pnl(1),
        "6h":  bucket_pnl(6),
        "24h": bucket_pnl(24),
        "7d":  bucket_pnl(168),
        "30d": bucket_pnl(720),
        "sparkline": sparkline,
    })


# --------------------------------------------------------------------------- #
# Stale Forecasts Summary — model freshness + affected positions count
# --------------------------------------------------------------------------- #

@app.route("/api/stale_forecasts_summary")
def stale_forecasts_summary():
    """Forecast freshness per model and count of open positions with stale data."""
    import json as _json
    stale_hours = PARAMS.stale_forecast_hours
    try:
        _row = _one("SELECT params_snapshot FROM cycle_ledger ORDER BY started_at DESC LIMIT 1")
        if _row and _row.get("params_snapshot"):
            _snap = _json.loads(_row["params_snapshot"])
            stale_hours = float(_snap.get("stale_forecast_hours", stale_hours))
    except Exception:
        pass

    models = _rows(
        """SELECT model_name,
                  COUNT(DISTINCT city || '|' || target_date) as coverage,
                  MAX(fetched_at) as last_fetched_at,
                  ROUND((julianday('now') - julianday(MAX(fetched_at))) * 24, 1) as hours_since_fetch
           FROM forecasts
           GROUP BY model_name
           ORDER BY hours_since_fetch ASC"""
    )

    affected = _one(
        """SELECT COUNT(*) as n FROM (
               SELECT p.id
               FROM positions p
               LEFT JOIN forecasts f ON f.city = p.city AND f.target_date = p.target_date
               WHERE p.status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')
               GROUP BY p.id
               HAVING MAX(f.fetched_at) IS NULL
                   OR ROUND((julianday('now') - julianday(MAX(f.fetched_at))) * 24, 1) > ?
           )""",
        (stale_hours,),
    )

    return jsonify({
        "models": models,
        "affected_positions": int(affected.get("n") or 0),
        "stale_threshold_hours": stale_hours,
    })


# --------------------------------------------------------------------------- #
# Backtest Summary — read last walk-forward results from data/backtest_results.json
# --------------------------------------------------------------------------- #

@app.route("/api/backtest_summary")
def backtest_summary():
    """Return last walk-forward backtest results (read-only, no computation)."""
    import json as _json, os as _os
    results_path = DATA_DIR / "backtest_results.json"
    try:
        with open(results_path) as f:
            data = _json.load(f)
        by_city = data.pop("by_city", {})
        cities = [{"city": k, **v} for k, v in by_city.items() if isinstance(v, dict)]
        cities.sort(key=lambda x: x.get("win_rate", 0), reverse=True)
        data["top_cities"] = cities[:5]
        data["bottom_cities"] = sorted(cities, key=lambda x: x.get("win_rate", 0))[:5]
        data["total_cities"] = len(cities)
        mtime = _os.path.getmtime(results_path)
        data["last_run"] = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
        return jsonify(data)
    except FileNotFoundError:
        return jsonify({"error": "No backtest results found. Run: python3 research/walk_forward.py"}), 404
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# --------------------------------------------------------------------------- #
# Health check
# --------------------------------------------------------------------------- #

@app.route("/api/equity_breakdown")
def equity_breakdown():
    with _db() as conn:
        port = conn.execute("SELECT bankroll, cash_available, total_pnl FROM portfolio WHERE id=1").fetchone()
        if not port:
            return jsonify({"error": "No portfolio row"}), 404

        # Get unrealized PnL from open positions via position_health computation
        try:
            unreal = conn.execute("""
                SELECT 0 as total_unrealized, COUNT(*) as open_count,
                       COALESCE(SUM(size_usd), 0) as open_notional
                FROM positions
                WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')
            """).fetchone()
        except Exception:
            unreal = {"total_unrealized": 0, "open_count": 0, "open_notional": 0}

        # Compute unrealized PnL using honest MTM helpers (raw mark + net liquidation)
        from dashboard.mtm_helpers import raw_mark_pnl as _raw_mark_pnl, net_liquidation_pnl as _net_liq_pnl
        open_pos_rows = conn.execute("""
            SELECT id, side, entry_price, current_price, size_usd, exchange
            FROM positions
            WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')
        """).fetchall()

        total_unrealized_raw = 0.0
        total_unrealized_net = 0.0
        for row in open_pos_rows:
            pos_dict = dict(row)
            cp = pos_dict.get("current_price")
            ep = float(pos_dict.get("entry_price") or 0)
            cp_f = float(cp) if cp is not None else ep
            total_unrealized_raw += _raw_mark_pnl(pos_dict, cp_f)
            total_unrealized_net += _net_liq_pnl(pos_dict, cp_f)

        cash = float(port["cash_available"] if port["cash_available"] is not None else port["bankroll"])
        realized = float(port["total_pnl"] if port["total_pnl"] is not None else 0.0)
        open_notional = float(unreal["open_notional"] if unreal["open_notional"] is not None else 0.0)

        # Invested at entry: use whitelist to match only truly open positions
        try:
            invested_row = conn.execute("""
                SELECT COALESCE(SUM(size_usd), 0) as invested_at_entry
                FROM positions
                WHERE status IN ('OPENED', 'HOLDING')
            """).fetchone()
            invested_at_entry = float(invested_row["invested_at_entry"] or 0.0)
        except Exception:
            invested_at_entry = open_notional

        # Correct formula: starting = cash + invested_at_entry + |realized_pnl|
        starting = cash + invested_at_entry + abs(realized)

        equity_raw = cash + invested_at_entry + total_unrealized_raw
        equity_net = cash + invested_at_entry + total_unrealized_net

        return jsonify({
            "starting_bankroll": round(starting, 2),
            "current_cash": round(cash, 2),
            "invested_at_entry": round(invested_at_entry, 2),
            "realized_pnl_total": round(realized, 2),
            "unrealized_pnl_raw_mark": round(total_unrealized_raw, 2),
            "unrealized_pnl_net_liquidation": round(total_unrealized_net, 2),
            "unrealized_pnl_open": round(total_unrealized_raw, 2),  # backward compat alias
            "equity_mtm_raw_mark": round(equity_raw, 2),
            "equity_mtm_net_liquidation": round(equity_net, 2),
            "equity_mark_to_market": round(equity_raw, 2),  # backward compat alias
            "honest_value": round(equity_net, 2),
            "open_count": int(unreal["open_count"] if unreal["open_count"] is not None else 0),
            "note": "starting = cash + invested_at_entry + |realized|; honest_value uses net_liquidation_pnl"
        })


@app.route("/api/city_performance")
def city_performance():
    rows = _rows("""
        SELECT
            city,
            COUNT(*) as total_trades,
            SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as wins,
            SUM(CASE WHEN realized_pnl <= 0 THEN 1 ELSE 0 END) as losses,
            ROUND(SUM(realized_pnl), 2) as total_pnl,
            ROUND(AVG(realized_pnl), 2) as avg_pnl
        FROM positions
        WHERE realized_pnl IS NOT NULL
        GROUP BY city
        ORDER BY total_pnl DESC
    """)

    # Also get open positions per city
    open_rows = _rows("""
        SELECT city, COUNT(*) as open_now, ROUND(SUM(size_usd), 2) as open_notional
        FROM positions
        WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')
        GROUP BY city
    """)
    open_map = {r["city"]: r for r in open_rows}

    result = []
    for r in rows:
        city = r["city"]
        wins = int(r["wins"] or 0)
        total = int(r["total_trades"] or 1)
        oi = open_map.get(city, {})
        result.append({
            "city": city,
            "total_trades": r["total_trades"],
            "wins": wins,
            "losses": int(r["losses"] or 0),
            "win_rate": round(wins / total, 3),
            "total_pnl": r["total_pnl"],
            "avg_pnl": r["avg_pnl"],
            "open_now": int(oi.get("open_now", 0)),
            "open_notional": float(oi.get("open_notional", 0.0) or 0.0),
        })
    return jsonify(result)


@app.route("/api/model_accuracy_matrix")
def model_accuracy_matrix():
    """Model × city accuracy matrix from forecast_bias data."""
    rows = _rows("""
        SELECT f.city, f.model_name,
               COUNT(*) as n_obs,
               ROUND(AVG(f.predicted_high_f - s.actual_high_f), 3) as bias_f,
               ROUND(AVG(ABS(f.predicted_high_f - s.actual_high_f)), 3) as mae_f
        FROM forecasts f
        JOIN settlement_cache s
          ON s.city = f.city AND s.target_date = f.target_date
        WHERE f.predicted_high_f IS NOT NULL
          AND s.actual_high_f IS NOT NULL
        GROUP BY f.city, f.model_name
        HAVING COUNT(*) >= 3
        ORDER BY f.city, mae_f ASC
    """)

    if not rows or (len(rows) == 1 and "error" in rows[0]):
        return jsonify({"note": "No settled forecasts yet — matrix not available", "rows": []})

    # Build list of models and cities
    models = sorted(set(r["model_name"] for r in rows))
    cities = sorted(set(r["city"] for r in rows))
    # pivot: city -> model -> mae
    matrix = {}
    for r in rows:
        city = r["city"]
        if city not in matrix:
            matrix[city] = {}
        matrix[city][r["model_name"]] = {
            "mae_f": r["mae_f"],
            "bias_f": r["bias_f"],
            "n_obs": r["n_obs"],
        }

    return jsonify({
        "models": models,
        "cities": cities,
        "matrix": matrix,
        "rows": rows,
    })


@app.route("/api/eval_replay_status")
def eval_replay_status():
    """Eval-replay summary: decision counts and timing from experiment_platform.db."""
    from pathlib import Path as _Path
    import sqlite3 as _sqlite3

    exp_path = _Path(DATA_DIR / "experiment_platform.db")
    if not exp_path.exists():
        return jsonify({
            "summary": {},
            "recent_timings_ms": [],
            "note": "experiment_platform.db not yet created",
        })

    try:
        exp_conn = _sqlite3.connect(f"file:{exp_path}?mode=ro", uri=True)
        exp_conn.row_factory = _sqlite3.Row
        try:
            summary_row = exp_conn.execute("""
                SELECT
                    COUNT(*) AS total_rows,
                    SUM(CASE WHEN delta_vs_official = 'eval_only_accept'   THEN 1 ELSE 0 END) AS eval_only_accepts,
                    SUM(CASE WHEN delta_vs_official = 'explore_only_accept' THEN 1 ELSE 0 END) AS explore_only_accepts,
                    SUM(CASE WHEN delta_vs_official IN ('same_accept','same_reject') THEN 1 ELSE 0 END) AS same_decision,
                    SUM(CASE WHEN classification IS NOT NULL                THEN 1 ELSE 0 END) AS settled_count,
                    SUM(CASE WHEN classification = 'TRUE_ACCEPT'            THEN 1 ELSE 0 END) AS true_accepts,
                    SUM(CASE WHEN classification = 'FALSE_ACCEPT'           THEN 1 ELSE 0 END) AS false_accepts,
                    SUM(CASE WHEN classification = 'TRUE_REJECT'            THEN 1 ELSE 0 END) AS true_rejects,
                    SUM(CASE WHEN classification = 'FALSE_REJECT'           THEN 1 ELSE 0 END) AS false_rejects
                FROM experiment_decisions
                WHERE variant_id = 'paper_eval'
                  AND created_at > datetime('now', '-7 days')
            """).fetchone()
            summary = dict(summary_row) if summary_row else {}
        finally:
            exp_conn.close()
    except Exception as exc:
        summary = {"error": str(exc)}

    # Timing from paper_bot.db.component_health where eval_replay logs overhead
    timings = _rows("""
        SELECT detail FROM component_health
        WHERE component = 'eval_replay' AND status = 'ran'
        ORDER BY id DESC LIMIT 50
    """)
    return jsonify({
        "summary": summary,
        "recent_timings_ms": timings,
    })


@app.route("/api/health")
def health():
    try:
        with _db() as c:
            c.execute("SELECT 1")
        return jsonify({"status": "ok", "db": DB_PATH})
    except Exception as exc:
        return jsonify({"status": "error", "detail": str(exc)}), 500


@app.route("/api/experiment_platform_status")
def experiment_platform_status():
    """Returns counts and worker health from experiment_platform.db."""
    from pathlib import Path as _Path
    p = _Path(DATA_DIR / "experiment_platform.db")
    if not p.exists():
        return jsonify({"status": "no_db", "snapshots": 0, "decisions": 0, "worker_status": "dead"})
    import sqlite3 as _sqlite3
    conn = _sqlite3.connect(str(p))
    conn.row_factory = _sqlite3.Row
    snapshots = decisions = settled = 0
    last_heartbeat = None
    try:
        snapshots = conn.execute("SELECT COUNT(*) FROM experiment_snapshots").fetchone()[0]
        decisions = conn.execute("SELECT COUNT(*) FROM experiment_decisions").fetchone()[0]
        settled = conn.execute(
            "SELECT COUNT(*) FROM experiment_decisions WHERE classification IS NOT NULL"
        ).fetchone()[0]
    except Exception:
        pass
    try:
        last_heartbeat = conn.execute(
            "SELECT MAX(timestamp) FROM experiment_health_log"
        ).fetchone()[0]
    except Exception:
        pass
    finally:
        conn.close()

    from datetime import datetime as _dt, timezone as _tz
    worker_status = "dead"
    if last_heartbeat:
        try:
            ts = _dt.fromisoformat(last_heartbeat.replace("Z", "+00:00"))
            age_minutes = (_dt.now(_tz.utc) - ts).total_seconds() / 60
            if age_minutes < 60:
                worker_status = "healthy"
            elif age_minutes < 180:
                worker_status = "stale"
        except Exception:
            pass

    return jsonify({
        "snapshots": snapshots,
        "decisions": decisions,
        "settled_decisions": settled,
        "last_heartbeat": last_heartbeat,
        "worker_status": worker_status,
    })


@app.route("/api/system_inventory")
def system_inventory():
    """Returns the generated inventory JSON if it exists."""
    from pathlib import Path as _Path
    import json as _json
    p = _Path(DATA_DIR / "system_inventory.json")
    if not p.exists():
        return jsonify({"error": "inventory not generated yet, run scripts/generate_system_inventory.py"}), 404
    return jsonify(_json.loads(p.read_text()))


def run(port: int = 6969, debug: bool = False) -> None:
    print(f"[dashboard] API server running on http://localhost:{port}")
    print(f"[dashboard] Reading from: {DB_PATH}")
    print("[dashboard] Open http://localhost:{port}/ in your browser".format(port=port))
    app.run(host="0.0.0.0", port=port, debug=debug)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=6969)
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    run(port=args.port, debug=args.debug)
