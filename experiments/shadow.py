"""
Experiment platform — Champion-Challenger Shadow League (Phase 7).

Runs challenger books in parallel with the official paper loop.
Writes ONLY to experiment DB. Never touches paper_bot.db.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import replace, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from shared.params import Params, get_cluster
from core.provenance import params_hash
from strategy_router.selector import select_signals

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
OVERRIDE_FILE = Path("data/experiment_overrides.json")

EXPERIMENT_CONTROLLED_PARAMS = frozenset([
    "round_trip_safety_factor",
    "max_positions_per_city",
    "max_portfolio_var95_pct",
])

EPOCH_CYCLES = 672           # 7 days × 96 cycles/day
MIN_SETTLED_REPLAY = 40
MIN_HOLDOUT_FAMILIES = 15
MIN_PROSPECTIVE_CYCLES = 100
MIN_PROMOTION_MARGIN = 0.02  # must beat champion by 2%+ composite
QUARANTINE_EPOCHS = 1

# Gate 6 — diversity minimums
MIN_UNIQUE_CITIES = 5
MIN_UNIQUE_CLUSTERS = 3
MIN_WINS = 10
MIN_LOSSES = 5

CHALLENGER_REGISTRY = [
    {"name": "relaxed_city_limit",   "param": "max_positions_per_city",    "value": 5},
    {"name": "tighter_city_limit",   "param": "max_positions_per_city",    "value": 2},
    {"name": "relaxed_safety",       "param": "round_trip_safety_factor",  "value": 1.0},
    {"name": "tighter_safety",       "param": "round_trip_safety_factor",  "value": 2.0},
    {"name": "relaxed_var",          "param": "max_portfolio_var95_pct",   "value": 0.15},
    {"name": "tighter_var",          "param": "max_portfolio_var95_pct",   "value": 0.07},
    # Diagnostic challengers: wider spread to ensure some decisions differ from champion
    {"name": "no_city_limit",        "param": "max_positions_per_city",    "value": 50},
    {"name": "very_relaxed_safety",  "param": "round_trip_safety_factor",  "value": 0.5},
    {"name": "aggressive_var",       "param": "max_portfolio_var95_pct",   "value": 0.30},
    {"name": "very_tighter_safety",  "param": "round_trip_safety_factor",  "value": 3.0},
]

# ---------------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------------

def is_feedback_enabled() -> bool:
    return os.environ.get("EXPERIMENT_FEEDBACK_ENABLED", "1") != "0"

# ---------------------------------------------------------------------------
# Compute effective champion
# ---------------------------------------------------------------------------

def compute_effective_champion(official_conn: sqlite3.Connection) -> Params:
    """
    Reconstruct exactly what main.py runs as effective params.
    Params() → load promoted_params → apply PAPER_PARAMS_OVERRIDES
    """
    from main import PAPER_PARAMS_OVERRIDES
    params = Params()
    try:
        rows = official_conn.execute(
            "SELECT key, value FROM promoted_params"
        ).fetchall()
        for row in rows:
            key, value = row[0], row[1]
            if hasattr(params, key):
                setattr(params, key, value)
    except Exception:
        pass  # no promoted_params table yet
    params = replace(params, **PAPER_PARAMS_OVERRIDES)
    return params

# ---------------------------------------------------------------------------
# DB Schema
# ---------------------------------------------------------------------------

_SHADOW_TABLES_SQL = """
    CREATE TABLE IF NOT EXISTS league_seasons (
        season_id              INTEGER PRIMARY KEY,
        champion_params_hash   TEXT NOT NULL,
        champion_code_version  TEXT,
        champion_params_json   TEXT,
        started_at_cycle       INT NOT NULL,
        ended_at_cycle         INT,
        status                 TEXT DEFAULT 'ACTIVE'
    );

    CREATE TABLE IF NOT EXISTS shadow_books (
        id                          TEXT PRIMARY KEY,
        season_id                   INT REFERENCES league_seasons(season_id),
        param_name                  TEXT NOT NULL,
        param_value                 REAL NOT NULL,
        champion_params_hash        TEXT NOT NULL,
        status                      TEXT DEFAULT 'ACTIVE',
        prospective_start_cycle     INT,
        snapshots_evaluated         INT DEFAULT 0,
        decisions_total             INT DEFAULT 0,
        decisions_accepted          INT DEFAULT 0,
        settled_total               INT DEFAULT 0,
        settled_won                 INT DEFAULT 0,
        running_pnl                 REAL DEFAULT 0.0,
        pnl_values_json             TEXT DEFAULT '[]',
        false_reject_count          INT DEFAULT 0,
        false_accept_count          INT DEFAULT 0,
        cluster_distribution_json   TEXT DEFAULT '{}',
        started_at                  TEXT,
        last_evaluated_at           TEXT,
        quarantined_until_epoch     INT,
        quarantine_param_family     TEXT
    );

    CREATE TABLE IF NOT EXISTS shadow_decisions (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        book_id             TEXT REFERENCES shadow_books(id),
        season_id           INT,
        snapshot_id         TEXT,
        snapshot_cycle      INT,
        match_key           TEXT,
        ticker              TEXT,
        city                TEXT,
        target_date         TEXT,
        side                TEXT,
        market_type         TEXT,
        high_f              REAL,
        decision            TEXT,
        reason              TEXT,
        size_usd            REAL,
        executable_price    REAL,
        champion_decision   TEXT,
        champion_reason     TEXT,
        champion_size_usd   REAL,
        outcome             REAL,
        actual_high_f       REAL,
        would_have_pnl      REAL,
        classification      TEXT,
        opportunity_family  TEXT,
        is_prospective      INT DEFAULT 0,
        settled_at          TEXT,
        created_at          TEXT
    );

    CREATE TABLE IF NOT EXISTS promotion_ledger (
        id              TEXT PRIMARY KEY,
        season_id       INT,
        book_id         TEXT,
        param_name      TEXT,
        old_value       REAL,
        new_value       REAL,
        champion_hash   TEXT,
        gate1_replay    REAL,
        gate1_n         INT,
        gate2_discovery REAL,
        gate2_holdout   REAL,
        gate2_families  INT,
        gate3_prospective REAL,
        gate3_cycles    INT,
        gate4_vetoes    TEXT,
        context_check   TEXT,
        evidence_json   TEXT,
        status          TEXT DEFAULT 'PROPOSED',
        proposed_at     TEXT,
        apply_at_season INT,
        applied_at      TEXT,
        reverted_at     TEXT,
        revert_reason   TEXT
    );
"""


def init_shadow_tables(conn: sqlite3.Connection) -> None:
    """Create shadow league tables (idempotent). Also adds processed_at to snapshots."""
    conn.executescript(_SHADOW_TABLES_SQL)
    # Add processed_at to experiment_snapshots if missing
    try:
        conn.execute("ALTER TABLE experiment_snapshots ADD COLUMN processed_at TEXT")
    except Exception:
        pass  # column already exists
    conn.commit()

# ---------------------------------------------------------------------------
# Season management
# ---------------------------------------------------------------------------

def get_or_create_season(conn: sqlite3.Connection, champion_hash: str, current_cycle: int) -> int:
    """Return active season_id, creating a new one if needed."""
    row = conn.execute(
        "SELECT season_id, champion_params_hash FROM league_seasons WHERE status='ACTIVE' LIMIT 1"
    ).fetchone()

    if row is not None:
        if row[0] is not None and row[1] == champion_hash:
            return row[0]
        # Champion changed — close old season
        close_season(conn, row[0], current_cycle)

    # Create new season
    from core.provenance import code_version
    conn.execute(
        "INSERT INTO league_seasons (champion_params_hash, champion_code_version, started_at_cycle, status) "
        "VALUES (?,?,?,'ACTIVE')",
        (champion_hash, code_version(), current_cycle),
    )
    conn.commit()
    season_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    return season_id


def close_season(conn: sqlite3.Connection, season_id: int, end_cycle: int) -> None:
    conn.execute(
        "UPDATE league_seasons SET status='CLOSED', ended_at_cycle=? WHERE season_id=?",
        (end_cycle, season_id),
    )
    conn.commit()

# ---------------------------------------------------------------------------
# Shadow book operations
# ---------------------------------------------------------------------------

def _get_current_epoch(current_cycle: int) -> int:
    return current_cycle // EPOCH_CYCLES


def ensure_shadow_books(
    conn: sqlite3.Connection,
    season_id: int,
    champion_hash: str,
    current_cycle: int,
) -> None:
    """Ensure all CHALLENGER_REGISTRY entries have a book for this season."""
    now = datetime.now(timezone.utc).isoformat()
    current_epoch = _get_current_epoch(current_cycle)

    for entry in CHALLENGER_REGISTRY:
        book_id = entry["name"]
        # Check if the book exists for ANY season (id is the primary key)
        existing = conn.execute(
            "SELECT id, season_id, status, quarantined_until_epoch, quarantine_param_family "
            "FROM shadow_books WHERE id=?",
            (book_id,),
        ).fetchone()

        if existing is None:
            # First time: insert fresh
            conn.execute(
                """INSERT INTO shadow_books
                   (id, season_id, param_name, param_value, champion_params_hash,
                    status, prospective_start_cycle, started_at)
                   VALUES (?,?,?,?,?,'ACTIVE',?,?)""",
                (book_id, season_id, entry["param"], entry["value"],
                 champion_hash, current_cycle, now),
            )
        elif existing[1] != season_id:
            # New season: reset book to fresh state for the new season
            conn.execute(
                """UPDATE shadow_books SET
                   season_id=?, champion_params_hash=?, status='ACTIVE',
                   prospective_start_cycle=?, snapshots_evaluated=0,
                   decisions_total=0, decisions_accepted=0,
                   settled_total=0, settled_won=0, running_pnl=0.0,
                   pnl_values_json='[]', false_reject_count=0, false_accept_count=0,
                   cluster_distribution_json='{}', started_at=?,
                   quarantined_until_epoch=NULL, quarantine_param_family=NULL
                   WHERE id=?""",
                (season_id, champion_hash, current_cycle, now, book_id),
            )
        elif existing[2] == "QUARANTINED":
            # Same season, check if quarantine expired
            quarantine_until = existing[3] or 0
            if current_epoch > quarantine_until:
                conn.execute(
                    "UPDATE shadow_books SET status='ACTIVE' WHERE id=?",
                    (book_id,),
                )
    conn.commit()


def _reconstruct_signals_from_snapshot(snapshot_row: dict) -> list:
    """Rebuild Signal objects from snapshot JSON."""
    from experiments.engine import _reconstruct_signals
    signals_json = snapshot_row.get("signals_json", "[]")
    try:
        signal_dicts = json.loads(signals_json or "[]")
    except Exception:
        signal_dicts = []
    return _reconstruct_signals(signal_dicts)


def evaluate_snapshot_for_books(
    conn: sqlite3.Connection,
    snapshot_row: dict,
    champion_params: Params,
    season_id: int,
) -> None:
    """Replay select_signals for each active book, comparing to champion."""
    now = datetime.now(timezone.utc).isoformat()
    snapshot_id = snapshot_row["snapshot_id"]
    snapshot_cycle = snapshot_row.get("cycle_number") or 0

    # Parse snapshot data
    signals = _reconstruct_signals_from_snapshot(snapshot_row)
    try:
        allocations = json.loads(snapshot_row.get("allocations_json") or "{}")
        open_positions = json.loads(snapshot_row.get("open_positions_json") or "[]")
        bankroll = float(snapshot_row.get("bankroll") or 1000.0)
        component_health = json.loads(snapshot_row.get("component_health_json") or "{}")
        degradation_multiplier = float(snapshot_row.get("degradation_multiplier") or 1.0)
    except Exception:
        allocations, open_positions, bankroll = {}, [], 1000.0
        component_health, degradation_multiplier = {}, 1.0

    # Replay champion
    champion_orders = select_signals(
        signals, allocations, open_positions, bankroll,
        champion_params, paper_mode=True,
        component_health=component_health,
        degradation_multiplier=degradation_multiplier,
    )
    champion_lookup: dict[str, dict] = {}
    for o in champion_orders:
        sig = o["signal"]
        key = f"{sig.ticker}|{sig.strategy_name}|{sig.side}"
        champion_lookup[key] = o

    # Get active books for this season
    books = conn.execute(
        "SELECT id, param_name, param_value, prospective_start_cycle "
        "FROM shadow_books WHERE season_id=? AND status='ACTIVE'",
        (season_id,),
    ).fetchall()

    for book in books:
        book_id = book[0]
        param_name = book[1]
        param_value = book[2]
        prospective_start_cycle = book[3] or 0

        # Build challenger params
        challenger_params = replace(champion_params, **{param_name: param_value})

        # Replay challenger
        challenger_orders = select_signals(
            signals, allocations, open_positions, bankroll,
            challenger_params, paper_mode=True,
            component_health=component_health,
            degradation_multiplier=degradation_multiplier,
        )
        challenger_lookup: dict[str, dict] = {}
        for o in challenger_orders:
            sig = o["signal"]
            key = f"{sig.ticker}|{sig.strategy_name}|{sig.side}"
            challenger_lookup[key] = o

        # Merge all signal keys
        all_keys = set(champion_lookup.keys()) | set(challenger_lookup.keys())

        # Load current cluster distribution
        row = conn.execute(
            "SELECT cluster_distribution_json FROM shadow_books WHERE id=? AND season_id=?",
            (book_id, season_id),
        ).fetchone()
        cluster_dist = json.loads(row[0] or "{}") if row else {}

        decisions_added = 0
        decisions_accepted = 0

        for key in all_keys:
            chall_order = challenger_lookup.get(key, {})
            champ_order = champion_lookup.get(key, {})

            # Get signal info from whichever has it
            ref_order = chall_order or champ_order
            sig = ref_order.get("signal")
            if sig is None:
                continue

            chall_accepted = chall_order.get("reason_skipped") is None if chall_order else False
            chall_reason = chall_order.get("reason_skipped") if chall_order else "not_evaluated"
            chall_size = float(chall_order.get("size_usd") or 0.0) if chall_order else 0.0

            champ_accepted = champ_order.get("reason_skipped") is None if champ_order else False
            champ_reason = champ_order.get("reason_skipped") if champ_order else "not_evaluated"
            champ_size = float(champ_order.get("size_usd") or 0.0) if champ_order else 0.0

            decision = "ACCEPT" if chall_accepted else "REJECT"
            is_prospective = 1 if snapshot_cycle >= prospective_start_cycle else 0
            opportunity_family = f"{sig.city}_{sig.target_date}"

            # Update cluster distribution
            cluster = get_cluster(sig.city)
            if cluster:
                cluster_dist[cluster] = cluster_dist.get(cluster, 0) + 1

            conn.execute(
                """INSERT INTO shadow_decisions
                   (book_id, season_id, snapshot_id, snapshot_cycle, match_key,
                    ticker, city, target_date, side, market_type, high_f,
                    decision, reason, size_usd, executable_price,
                    champion_decision, champion_reason, champion_size_usd,
                    opportunity_family, is_prospective, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    book_id, season_id, snapshot_id, snapshot_cycle, key,
                    sig.ticker, sig.city, sig.target_date, sig.side,
                    getattr(sig, "market_type", None),
                    getattr(sig, "high_f", None),
                    decision, chall_reason, chall_size,
                    getattr(sig, "executable_price", 0.5),
                    "ACCEPT" if champ_accepted else "REJECT",
                    champ_reason, champ_size,
                    opportunity_family, is_prospective, now,
                ),
            )
            decisions_added += 1
            if chall_accepted:
                decisions_accepted += 1

        # Update book counters + cluster_distribution
        conn.execute(
            """UPDATE shadow_books SET
               snapshots_evaluated = snapshots_evaluated + 1,
               decisions_total = decisions_total + ?,
               decisions_accepted = decisions_accepted + ?,
               last_evaluated_at = ?,
               cluster_distribution_json = ?
               WHERE id=? AND season_id=?""",
            (decisions_added, decisions_accepted, now,
             json.dumps(cluster_dist), book_id, season_id),
        )

        # Dormancy check: if 20+ snapshots evaluated with 0 decision diffs, mark DORMANT
        snap_count = conn.execute(
            "SELECT snapshots_evaluated FROM shadow_books WHERE id=? AND season_id=?",
            (book_id, season_id),
        ).fetchone()
        if snap_count and snap_count[0] >= 20:
            diff_count = conn.execute(
                "SELECT COUNT(*) FROM shadow_decisions "
                "WHERE book_id=? AND decision != champion_decision",
                (book_id,),
            ).fetchone()[0]
            if diff_count == 0:
                conn.execute(
                    "UPDATE shadow_books SET status='DORMANT' WHERE id=? AND season_id=?",
                    (book_id, season_id),
                )
                print(f"[shadow] book {book_id} marked DORMANT (0 diffs after {snap_count[0]} snapshots)")

    # Mark snapshot processed
    conn.execute(
        "UPDATE experiment_snapshots SET processed_at=? WHERE snapshot_id=?",
        (now, snapshot_id),
    )
    conn.commit()


def settle_shadow_decisions(
    conn: sqlite3.Connection,
    official_conn: sqlite3.Connection,
) -> int:
    """Settle unsettled shadow decisions against settlement_cache."""
    unsettled = conn.execute(
        """SELECT id, book_id, season_id, city, target_date, market_type, high_f,
           executable_price, size_usd, decision, side
           FROM shadow_decisions WHERE classification IS NULL"""
    ).fetchall()

    settled_count = 0
    now = datetime.now(timezone.utc).isoformat()
    book_pnl_updates: dict[str, list[float]] = {}
    book_counters: dict[str, dict] = {}

    for row in unsettled:
        # Columns: id(0), book_id(1), season_id(2), city(3), target_date(4),
        #          market_type(5), high_f(6), executable_price(7), size_usd(8),
        #          decision(9), side(10)
        city = row[3]
        target_date = row[4]
        if not city or not target_date:
            continue

        sc = official_conn.execute(
            "SELECT actual_high_f FROM settlement_cache WHERE city=? AND target_date=?",
            (city, target_date),
        ).fetchone()
        if sc is None or sc[0] is None:
            continue

        actual = float(sc[0])
        market_type = (row[5] or "above").lower()
        high_f = row[6]

        if market_type == "above":
            yes_won = actual >= high_f if high_f is not None else False
        elif market_type == "below":
            yes_won = actual <= high_f if high_f is not None else False
        elif market_type == "band":
            yes_won = high_f is not None and actual <= high_f  # simplified for band
        else:
            continue

        side = (row[10] or "YES").upper()
        would_have_won = yes_won if side == "YES" else not yes_won

        entry_price = max(float(row[7] or 0.5), 0.01)
        decision = row[9]

        if decision == "ACCEPT":
            size = float(row[8] or 0.0)
            if would_have_won:
                raw_pnl = size * (1.0 / entry_price - 1.0)
                # Cap per-trade PnL to prevent cheap-bucket distortion
                pnl = min(raw_pnl, max(size * 3.0, 200.0))
                classification = "TRUE_ACCEPT"
            else:
                raw_pnl = -size
                # Floor per-trade loss
                pnl = max(raw_pnl, min(-size, -200.0))
                classification = "FALSE_ACCEPT"
            # Only ACCEPT decisions contribute to running_pnl
            running_pnl_contribution = pnl
        else:
            # REJECT: zero PnL (accept-only tracking)
            pnl = 0.0
            if would_have_won:
                classification = "FALSE_REJECT"
            else:
                classification = "TRUE_REJECT"
            running_pnl_contribution = 0.0

        conn.execute(
            "UPDATE shadow_decisions SET actual_high_f=?, would_have_pnl=?, "
            "classification=?, settled_at=?, outcome=? WHERE id=?",
            (actual, pnl, classification, now, 1 if would_have_won else 0, row[0]),
        )

        book_id = row[1]
        book_pnl_updates.setdefault(book_id, []).append(running_pnl_contribution)
        c = book_counters.setdefault(book_id, {
            "settled": 0, "won": 0, "false_reject": 0, "false_accept": 0
        })
        c["settled"] += 1
        if would_have_won:
            c["won"] += 1
        if classification == "FALSE_REJECT":
            c["false_reject"] += 1
        if classification == "FALSE_ACCEPT":
            c["false_accept"] += 1
        settled_count += 1

    # Update book running metrics
    for book_id, pnls in book_pnl_updates.items():
        row = conn.execute(
            "SELECT pnl_values_json, running_pnl FROM shadow_books WHERE id=?",
            (book_id,),
        ).fetchone()
        if row is None:
            continue
        existing_pnls = json.loads(row[0] or "[]")
        existing_pnls.extend(pnls)
        counters = book_counters.get(book_id, {})
        conn.execute(
            """UPDATE shadow_books SET
               running_pnl = running_pnl + ?,
               pnl_values_json = ?,
               settled_total = settled_total + ?,
               settled_won = settled_won + ?,
               false_reject_count = false_reject_count + ?,
               false_accept_count = false_accept_count + ?
               WHERE id=?""",
            (sum(pnls), json.dumps(existing_pnls),
             counters.get("settled", 0), counters.get("won", 0),
             counters.get("false_reject", 0), counters.get("false_accept", 0),
             book_id),
        )

    conn.commit()
    return settled_count

# ---------------------------------------------------------------------------
# Promotion gates
# ---------------------------------------------------------------------------

def _composite_score(challenger_decisions: list[dict], champion_decisions: list[dict]) -> float:
    """Compute composite score: 0.35*delta_pnl + 0.25*delta_wr - 0.20*delta_fr - 0.20*variance_penalty."""
    def _metrics(decisions):
        accepted = [d for d in decisions if d.get("decision") == "ACCEPT"]
        pnls = [d.get("would_have_pnl", 0.0) or 0.0 for d in accepted]
        won = sum(1 for d in accepted if d.get("outcome", 0) == 1)
        fr = sum(1 for d in decisions if d.get("classification") == "FALSE_REJECT")
        return pnls, won / max(len(accepted), 1), fr / max(len(decisions), 1)

    c_pnls, c_wr, c_fr = _metrics(challenger_decisions)
    ch_pnls, ch_wr, ch_fr = _metrics(champion_decisions)

    avg_c = sum(c_pnls) / max(len(c_pnls), 1)
    avg_ch = sum(ch_pnls) / max(len(ch_pnls), 1)
    scale = max(abs(avg_ch), 1.0)
    delta_pnl = (avg_c - avg_ch) / scale

    delta_wr = c_wr - ch_wr
    delta_fr = c_fr - ch_fr

    import statistics
    std_c = statistics.stdev(c_pnls) if len(c_pnls) >= 2 else 0.0
    std_ch = statistics.stdev(ch_pnls) if len(ch_pnls) >= 2 else 0.0
    variance_ratio = std_c / max(std_ch, 0.01)

    return (
        0.35 * delta_pnl
        + 0.25 * delta_wr
        - 0.20 * delta_fr
        - 0.20 * max(0.0, variance_ratio - 1.0)
    )


def _load_settled_decisions(conn: sqlite3.Connection, book_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT decision, reason, size_usd, executable_price, outcome,
                  would_have_pnl, classification, opportunity_family,
                  is_prospective, snapshot_cycle, city
           FROM shadow_decisions
           WHERE book_id=? AND classification IS NOT NULL""",
        (book_id,),
    ).fetchall()
    return [dict(zip(
        ["decision", "reason", "size_usd", "executable_price", "outcome",
         "would_have_pnl", "classification", "opportunity_family",
         "is_prospective", "snapshot_cycle", "city"], r
    )) for r in rows]


def _load_champion_decisions_mirror(conn: sqlite3.Connection, book_id: str) -> list[dict]:
    """Build champion-equivalent decisions from shadow_decisions using champion fields."""
    rows = conn.execute(
        """SELECT champion_decision, champion_reason,
                  champion_size_usd, executable_price,
                  outcome, would_have_pnl, classification, opportunity_family,
                  is_prospective, snapshot_cycle, city
           FROM shadow_decisions
           WHERE book_id=? AND classification IS NOT NULL""",
        (book_id,),
    ).fetchall()
    # Reconstruct champion pnl from outcome and champion_size
    result = []
    for r in rows:
        d = {
            "decision": r[0],
            "reason": r[1],
            "size_usd": r[2],
            "executable_price": r[3],
            "outcome": r[4],
            "would_have_pnl": r[5],
            "classification": r[6],
            "opportunity_family": r[7],
            "is_prospective": r[8],
            "snapshot_cycle": r[9],
            "city": r[10],
        }
        # Recompute would_have_pnl for champion side
        price = max(float(d.get("executable_price") or 0.5), 0.01)
        size = float(d.get("size_usd") or 0.0)
        won = d.get("outcome", 0) == 1
        if d["decision"] == "ACCEPT":
            d["would_have_pnl"] = size * (1.0 / price - 1.0) if won else -size
        else:
            d["would_have_pnl"] = 50.0 * (1.0 / price - 1.0) if won else -50.0
        result.append(d)
    return result


def check_gate1_replay(conn: sqlite3.Connection, book_id: str) -> dict:
    decisions = _load_settled_decisions(conn, book_id)
    champ_decisions = _load_champion_decisions_mirror(conn, book_id)
    n = len(decisions)
    if n < MIN_SETTLED_REPLAY:
        return {"passed": False, "score": 0.0, "n": n, "reason": f"insufficient ({n} < {MIN_SETTLED_REPLAY})"}
    score = _composite_score(decisions, champ_decisions)
    passed = score > MIN_PROMOTION_MARGIN
    return {"passed": passed, "score": score, "n": n}


def check_gate2_holdout(conn: sqlite3.Connection, book_id: str) -> dict:
    decisions = _load_settled_decisions(conn, book_id)
    champ_decisions = _load_champion_decisions_mirror(conn, book_id)

    # Group by opportunity_family
    families = sorted(set(d["opportunity_family"] for d in decisions if d.get("opportunity_family")))
    n_families = len(families)

    if n_families < MIN_HOLDOUT_FAMILIES:
        return {
            "passed": False, "discovery_score": 0.0, "holdout_score": 0.0,
            "holdout_families": n_families,
            "reason": f"insufficient families ({n_families} < {MIN_HOLDOUT_FAMILIES})"
        }

    split = int(len(families) * 0.70)
    discovery_families = set(families[:split])
    holdout_families = set(families[split:])

    def _filter_by_families(decs, fams):
        return [d for d in decs if d.get("opportunity_family") in fams]

    disc_d = _filter_by_families(decisions, discovery_families)
    disc_ch = _filter_by_families(champ_decisions, discovery_families)
    hold_d = _filter_by_families(decisions, holdout_families)
    hold_ch = _filter_by_families(champ_decisions, holdout_families)

    disc_score = _composite_score(disc_d, disc_ch) if disc_d else -1.0
    hold_score = _composite_score(hold_d, hold_ch) if hold_d else -1.0

    passed = disc_score > 0 and hold_score > 0
    return {
        "passed": passed,
        "discovery_score": disc_score,
        "holdout_score": hold_score,
        "holdout_families": len(holdout_families),
    }


def check_gate3_prospective(conn: sqlite3.Connection, book_id: str) -> dict:
    # Only prospective decisions
    rows = conn.execute(
        """SELECT decision, reason, size_usd, executable_price, outcome,
                  would_have_pnl, classification, opportunity_family,
                  is_prospective, snapshot_cycle, city
           FROM shadow_decisions
           WHERE book_id=? AND classification IS NOT NULL AND is_prospective=1""",
        (book_id,),
    ).fetchall()
    decisions = [dict(zip(
        ["decision", "reason", "size_usd", "executable_price", "outcome",
         "would_have_pnl", "classification", "opportunity_family",
         "is_prospective", "snapshot_cycle", "city"], r
    )) for r in rows]

    champ_rows = conn.execute(
        """SELECT champion_decision, champion_reason,
                  champion_size_usd, executable_price,
                  outcome, would_have_pnl, classification, opportunity_family,
                  is_prospective, snapshot_cycle, city
           FROM shadow_decisions
           WHERE book_id=? AND classification IS NOT NULL AND is_prospective=1""",
        (book_id,),
    ).fetchall()
    champ_decisions = []
    for r in champ_rows:
        d = {
            "decision": r[0],
            "reason": r[1],
            "size_usd": r[2],
            "executable_price": r[3],
            "outcome": r[4],
            "would_have_pnl": r[5],
            "classification": r[6],
            "opportunity_family": r[7],
            "is_prospective": r[8],
            "snapshot_cycle": r[9],
            "city": r[10],
        }
        price = max(float(d.get("executable_price") or 0.5), 0.01)
        size = float(d.get("size_usd") or 0.0)
        won = d.get("outcome", 0) == 1
        if d["decision"] == "ACCEPT":
            d["would_have_pnl"] = size * (1.0 / price - 1.0) if won else -size
        else:
            d["would_have_pnl"] = 50.0 * (1.0 / price - 1.0) if won else -50.0
        champ_decisions.append(d)

    # Count distinct prospective snapshot cycles
    prospective_cycles_row = conn.execute(
        "SELECT COUNT(DISTINCT snapshot_cycle) FROM shadow_decisions WHERE book_id=? AND is_prospective=1",
        (book_id,),
    ).fetchone()
    prospective_cycles = prospective_cycles_row[0] if prospective_cycles_row else 0

    if prospective_cycles < MIN_PROSPECTIVE_CYCLES:
        return {
            "passed": False, "score": 0.0,
            "prospective_cycles": prospective_cycles, "prospective_n": len(decisions),
            "reason": f"insufficient prospective cycles ({prospective_cycles} < {MIN_PROSPECTIVE_CYCLES})"
        }

    score = _composite_score(decisions, champ_decisions) if decisions else -1.0
    passed = score > 0
    return {
        "passed": passed, "score": score,
        "prospective_cycles": prospective_cycles, "prospective_n": len(decisions),
    }


def check_gate4_stability(conn: sqlite3.Connection, book_id: str) -> dict:
    import statistics

    book = conn.execute(
        "SELECT pnl_values_json, false_accept_count, decisions_accepted FROM shadow_books WHERE id=?",
        (book_id,),
    ).fetchone()
    if book is None:
        return {"passed": False, "vetoes": ["book not found"]}

    pnls = json.loads(book[0] or "[]")
    champ_pnls = _extract_champion_pnls(conn, book_id)

    vetoes = []

    # a. Variance check
    if len(pnls) >= 2 and len(champ_pnls) >= 2:
        std_c = statistics.stdev(pnls)
        std_ch = statistics.stdev(champ_pnls)
        if std_c > 2 * max(std_ch, 0.01):
            vetoes.append("pnl_variance_too_high")

    # b. False accept check (compare to champion false accepts)
    champ_fa = conn.execute(
        "SELECT COUNT(*) FROM shadow_decisions WHERE book_id=? AND classification='FALSE_ACCEPT' AND champion_decision='ACCEPT'",
        (book_id,),
    ).fetchone()[0]
    challenger_fa = book[1] or 0
    if challenger_fa > 1.5 * max(champ_fa, 1):
        vetoes.append("false_accept_too_high")

    # c. Trade collapse
    champ_accepted = conn.execute(
        "SELECT COUNT(*) FROM shadow_decisions WHERE book_id=? AND champion_decision='ACCEPT'",
        (book_id,),
    ).fetchone()[0]
    challenger_accepted = book[2] or 0
    if challenger_accepted < 0.5 * max(champ_accepted, 1):
        vetoes.append("trade_collapse")

    # d. Cluster concentration
    cluster_dist = {}
    try:
        cluster_dist = json.loads(
            conn.execute("SELECT cluster_distribution_json FROM shadow_books WHERE id=?", (book_id,)).fetchone()[0] or "{}"
        )
    except Exception:
        pass
    total_cluster = sum(cluster_dist.values())
    if total_cluster > 0:
        for cluster, count in cluster_dist.items():
            if count / total_cluster > 0.60:
                vetoes.append(f"over_concentrated_{cluster}")
                break

    return {"passed": len(vetoes) == 0, "vetoes": vetoes}


def _extract_champion_pnls(conn: sqlite3.Connection, book_id: str) -> list[float]:
    """Reconstruct champion-equivalent PnL from shadow decisions."""
    rows = conn.execute(
        """SELECT champion_decision, executable_price, champion_size_usd, outcome
           FROM shadow_decisions WHERE book_id=? AND classification IS NOT NULL""",
        (book_id,),
    ).fetchall()
    pnls = []
    for r in rows:
        price = max(float(r[1] or 0.5), 0.01)
        size = float(r[2] or 0.0)
        won = r[3] == 1
        if r[0] == "ACCEPT":
            pnls.append(size * (1.0 / price - 1.0) if won else -size)
        else:
            pnls.append(50.0 * (1.0 / price - 1.0) if won else -50.0)
    return pnls


def check_context_sanity(conn: sqlite3.Connection, book_id: str) -> dict:
    """Per-cluster composite score check. Fail if any cluster has score < -0.10."""
    rows = conn.execute(
        """SELECT city, decision, reason, size_usd, executable_price, outcome,
                  would_have_pnl, classification
           FROM shadow_decisions WHERE book_id=? AND classification IS NOT NULL""",
        (book_id,),
    ).fetchall()

    cluster_decisions: dict[str, list[dict]] = {}
    for r in rows:
        cluster = get_cluster(r[0]) or "unknown"
        cluster_decisions.setdefault(cluster, []).append({
            "city": r[0], "decision": r[1], "reason": r[2],
            "size_usd": r[3], "executable_price": r[4],
            "outcome": r[5], "would_have_pnl": r[6], "classification": r[7],
        })

    champ_rows = conn.execute(
        """SELECT city, champion_decision, champion_reason,
                  champion_size_usd, executable_price,
                  outcome, would_have_pnl, classification
           FROM shadow_decisions WHERE book_id=? AND classification IS NOT NULL""",
        (book_id,),
    ).fetchall()
    cluster_champ: dict[str, list[dict]] = {}
    for r in champ_rows:
        cluster = get_cluster(r[0]) or "unknown"
        d = {
            "city": r[0], "decision": r[1], "reason": r[2],
            "size_usd": r[3], "executable_price": r[4],
            "outcome": r[5], "would_have_pnl": r[6], "classification": r[7],
        }
        price = max(float(d.get("executable_price") or 0.5), 0.01)
        size = float(d.get("size_usd") or 0.0)
        won = d.get("outcome", 0) == 1
        if d["decision"] == "ACCEPT":
            d["would_have_pnl"] = size * (1.0 / price - 1.0) if won else -size
        else:
            d["would_have_pnl"] = 50.0 * (1.0 / price - 1.0) if won else -50.0
        cluster_champ.setdefault(cluster, []).append(d)

    cluster_scores = {}
    failed_clusters = []
    for cluster, decs in cluster_decisions.items():
        if len(decs) < 5:
            continue
        champ_decs = cluster_champ.get(cluster, [])
        score = _composite_score(decs, champ_decs)
        cluster_scores[cluster] = score
        if score < -0.10:
            failed_clusters.append(cluster)

    return {
        "passed": len(failed_clusters) == 0,
        "cluster_scores": cluster_scores,
        "failed_clusters": failed_clusters,
    }


def check_diversity(conn: sqlite3.Connection, book_id: str) -> dict:
    """Gate 6: evidence must span enough cities, clusters, and outcome types."""
    rows = conn.execute(
        "SELECT city, classification FROM shadow_decisions WHERE book_id=? AND classification IS NOT NULL",
        (book_id,)
    ).fetchall()
    if not rows:
        return {"passed": False, "reason": "no_settled_decisions"}

    cities: set = set()
    clusters_seen: set = set()
    wins = 0
    losses = 0

    from shared.params import Params
    _clusters = Params().clusters
    _city_to_cluster: dict = {}
    for cl, cs in _clusters.items():
        for c in cs:
            _city_to_cluster[c] = cl

    for r in rows:
        city = r["city"] if isinstance(r, dict) or hasattr(r, "keys") else r[0]
        classification = r["classification"] if isinstance(r, dict) or hasattr(r, "keys") else r[1]
        if city:
            cities.add(city)
            cl = _city_to_cluster.get(city)
            if cl:
                clusters_seen.add(cl)
        if classification in ("TRUE_ACCEPT",):
            wins += 1
        elif classification in ("FALSE_ACCEPT",):
            losses += 1

    reasons = []
    if len(cities) < MIN_UNIQUE_CITIES:
        reasons.append(f"cities={len(cities)}<{MIN_UNIQUE_CITIES}")
    if len(clusters_seen) < MIN_UNIQUE_CLUSTERS:
        reasons.append(f"clusters={len(clusters_seen)}<{MIN_UNIQUE_CLUSTERS}")
    if wins < MIN_WINS:
        reasons.append(f"wins={wins}<{MIN_WINS}")
    if losses < MIN_LOSSES:
        reasons.append(f"losses={losses}<{MIN_LOSSES}")

    return {
        "passed": len(reasons) == 0,
        "unique_cities": len(cities),
        "unique_clusters": len(clusters_seen),
        "wins": wins,
        "losses": losses,
        "reason": "; ".join(reasons) if reasons else None,
    }


def check_promotion_eligibility(
    conn: sqlite3.Connection,
    book_id: str,
    current_cycle: int,
    season_id: int,
) -> dict:
    """Run all 6 checks and verify timing constraints."""
    # Timing: must be in last 5 cycles of season
    cycles_into_season = current_cycle % EPOCH_CYCLES if EPOCH_CYCLES > 0 else 0
    in_proposal_window = cycles_into_season >= (EPOCH_CYCLES - 5)

    if not in_proposal_window:
        return {
            "eligible": False,
            "reason_if_not": f"not in proposal window (cycle {cycles_into_season}/{EPOCH_CYCLES})",
        }

    # Only one proposal per season
    other_proposed = conn.execute(
        "SELECT COUNT(*) FROM shadow_books WHERE season_id=? AND status='PROMOTION_PROPOSED' AND id!=?",
        (season_id, book_id),
    ).fetchone()[0]
    if other_proposed > 0:
        return {"eligible": False, "reason_if_not": "another book already proposed this season"}

    g1 = check_gate1_replay(conn, book_id)
    g2 = check_gate2_holdout(conn, book_id)
    g3 = check_gate3_prospective(conn, book_id)
    g4 = check_gate4_stability(conn, book_id)
    ctx = check_context_sanity(conn, book_id)
    diversity = check_diversity(conn, book_id)

    all_passed = (
        g1["passed"] and g2["passed"] and g3["passed"]
        and g4["passed"] and ctx["passed"] and diversity["passed"]
    )

    return {
        "eligible": all_passed,
        "gates": {"g1": g1, "g2": g2, "g3": g3, "g4": g4, "context": ctx, "diversity": diversity},
        "reason_if_not": "" if all_passed else "one or more gates failed",
    }

# ---------------------------------------------------------------------------
# Promotion lifecycle
# ---------------------------------------------------------------------------

def propose_promotion(conn: sqlite3.Connection, book_id: str, season_id: int) -> str:
    """Insert into promotion_ledger; does NOT write override file."""
    import uuid

    book = conn.execute(
        "SELECT param_name, param_value, champion_params_hash FROM shadow_books WHERE id=?",
        (book_id,),
    ).fetchone()
    if book is None:
        raise ValueError(f"Book not found: {book_id}")

    g1 = check_gate1_replay(conn, book_id)
    g2 = check_gate2_holdout(conn, book_id)
    g3 = check_gate3_prospective(conn, book_id)
    g4 = check_gate4_stability(conn, book_id)
    ctx = check_context_sanity(conn, book_id)

    ledger_id = uuid.uuid4().hex[:16]
    now = datetime.now(timezone.utc).isoformat()

    # Get current champion value for this param
    champion_default = getattr(Params(), book[0], None)

    conn.execute(
        """INSERT INTO promotion_ledger
           (id, season_id, book_id, param_name, old_value, new_value, champion_hash,
            gate1_replay, gate1_n, gate2_discovery, gate2_holdout, gate2_families,
            gate3_prospective, gate3_cycles, gate4_vetoes, context_check,
            status, proposed_at, apply_at_season)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'PROPOSED',?,?)""",
        (
            ledger_id, season_id, book_id,
            book[0], champion_default, book[1],
            book[2],
            g1.get("score"), g1.get("n"),
            g2.get("discovery_score"), g2.get("holdout_score"), g2.get("holdout_families"),
            g3.get("score"), g3.get("prospective_cycles"),
            json.dumps(g4.get("vetoes", [])),
            json.dumps(ctx.get("cluster_scores", {})),
            now, season_id + 1,
        ),
    )
    conn.execute(
        "UPDATE shadow_books SET status='PROMOTION_PROPOSED' WHERE id=?",
        (book_id,),
    )
    conn.commit()
    return ledger_id


def apply_promotion(conn: sqlite3.Connection, ledger_id: str) -> None:
    """Write override file atomically and update ledger status."""
    ledger = conn.execute(
        "SELECT id, season_id, book_id, param_name, old_value, new_value, champion_hash, "
        "status, apply_at_season FROM promotion_ledger WHERE id=?", (ledger_id,)
    ).fetchone()
    if ledger is None:
        raise ValueError(f"Ledger not found: {ledger_id}")
    if ledger[7] != "PROPOSED":
        raise ValueError(f"Ledger status is {ledger[7]}, expected PROPOSED")

    # Get current season to verify apply_at_season
    active_season = conn.execute(
        "SELECT season_id FROM league_seasons WHERE status='ACTIVE' LIMIT 1"
    ).fetchone()
    current_season_id = active_season[0] if active_season else None
    apply_at_season = ledger[8]
    if current_season_id is None or current_season_id < apply_at_season:
        raise ValueError(
            f"Cannot apply yet — apply_at_season={apply_at_season}, "
            f"current={current_season_id}"
        )

    now = datetime.now(timezone.utc).isoformat()
    override_data = {
        "param_name": ledger[3],
        "value": ledger[5],
        "ledger_id": ledger_id,
        "champion_hash": ledger[6],
        "applied_at": now,
        "season_id": ledger[1],
    }

    # Atomic write via temp file
    tmp = OVERRIDE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(override_data, indent=2))
    tmp.rename(OVERRIDE_FILE)

    conn.execute(
        "UPDATE promotion_ledger SET status='APPLIED', applied_at=? WHERE id=?",
        (now, ledger_id),
    )
    book_id = ledger[2]
    param_name = ledger[3]
    conn.execute(
        "UPDATE shadow_books SET status='PROMOTED' WHERE id=?",
        (book_id,),
    )
    # Quarantine other books for same param family
    current_epoch = _get_current_epoch(current_season_id * EPOCH_CYCLES)
    conn.execute(
        """UPDATE shadow_books SET status='QUARANTINED',
           quarantined_until_epoch=?, quarantine_param_family=?
           WHERE param_name=? AND id!=? AND status='ACTIVE'""",
        (current_epoch + QUARANTINE_EPOCHS, param_name,
         param_name, book_id),
    )
    conn.commit()


def emergency_revert(conn: sqlite3.Connection, ledger_id: str, reason: str) -> None:
    """Clear override file and mark ledger as emergency reverted."""
    # Write empty JSON atomically
    tmp = OVERRIDE_FILE.with_suffix(".json.tmp")
    tmp.write_text("{}")
    tmp.rename(OVERRIDE_FILE)

    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE promotion_ledger SET status='EMERGENCY_REVERTED', reverted_at=?, revert_reason=? WHERE id=?",
        (now, reason, ledger_id),
    )
    # Get book_id and quarantine it
    ledger = conn.execute(
        "SELECT book_id, param_name FROM promotion_ledger WHERE id=?", (ledger_id,)
    ).fetchone()
    if ledger:
        active_season = conn.execute(
            "SELECT season_id FROM league_seasons WHERE status='ACTIVE' LIMIT 1"
        ).fetchone()
        current_season_id = active_season[0] if active_season else 0
        current_epoch = _get_current_epoch(current_season_id * EPOCH_CYCLES)
        conn.execute(
            """UPDATE shadow_books SET status='QUARANTINED',
               quarantined_until_epoch=?, quarantine_param_family=?
               WHERE param_name=? AND status IN ('ACTIVE', 'PROMOTED', 'PROMOTION_PROPOSED')""",
            (current_epoch + QUARANTINE_EPOCHS, ledger[1], ledger[1]),
        )
    conn.commit()


def load_champion_override() -> dict:
    """Load champion override from file. Returns {} if not enabled, missing, or corrupt."""
    if not is_feedback_enabled():
        return {}
    if not OVERRIDE_FILE.exists():
        return {}
    try:
        data = json.loads(OVERRIDE_FILE.read_text())
        if not data:
            return {}
        param_name = data.get("param_name")
        value = data.get("value")
        if param_name not in EXPERIMENT_CONTROLLED_PARAMS:
            return {}
        return {param_name: value}
    except Exception:
        return {}
