"""
Tests for the Champion-Challenger Shadow League (Phase 7).

All DBs are isolated in tmp_path. Never opens paper_bot.db or bot.db.
Uses PRAGMA foreign_keys = OFF (factories enforce this automatically).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import asdict
from pathlib import Path

import pytest

from experiments.shadow import (
    CHALLENGER_REGISTRY,
    EPOCH_CYCLES,
    EXPERIMENT_CONTROLLED_PARAMS,
    MIN_LOSSES,
    MIN_PROMOTION_MARGIN,
    MIN_SETTLED_REPLAY,
    MIN_UNIQUE_CITIES,
    MIN_UNIQUE_CLUSTERS,
    MIN_WINS,
    _composite_score,
    _extract_champion_pnls,
    _get_current_epoch,
    apply_promotion,
    check_diversity,
    check_gate1_replay,
    check_gate2_holdout,
    check_gate3_prospective,
    check_gate4_stability,
    check_context_sanity,
    check_promotion_eligibility,
    close_season,
    compute_effective_champion,
    emergency_revert,
    ensure_shadow_books,
    evaluate_snapshot_for_books,
    get_or_create_season,
    init_shadow_tables,
    is_feedback_enabled,
    load_champion_override,
    propose_promotion,
    settle_shadow_decisions,
    OVERRIDE_FILE,
)
from experiments.storage import init_experiment_db
from shared.params import Params
from strategies.base import Signal
from state.db import init_db


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _make_exp_db(tmp_path: Path) -> sqlite3.Connection:
    """Create an isolated experiment DB."""
    db_path = tmp_path / "exp.db"
    conn = init_experiment_db(db_path)
    conn.execute("PRAGMA foreign_keys = OFF")
    init_shadow_tables(conn)
    return conn


def _make_official_db(tmp_path: Path) -> sqlite3.Connection:
    """Create a minimal official DB with settlement_cache."""
    db_path = tmp_path / "official.db"
    conn = init_db(db_path)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS settlement_cache (
            city TEXT, target_date TEXT, actual_high_f REAL,
            station TEXT, fetched_at TEXT,
            PRIMARY KEY (city, target_date)
        )"""
    )
    conn.commit()
    return conn


def _make_signal(city: str = "NYC", ticker: str = "TKR-NYC",
                 executable_edge: float = 0.10) -> Signal:
    return Signal(
        strategy_name="value_entry",
        market_id=f"mkt-{ticker}",
        ticker=ticker,
        source="kalshi",
        city=city,
        target_date="2026-06-01",
        market_type="above",
        high_f=75.0,
        market_price=0.45,
        fair_value=0.55,
        executable_price=0.51,
        edge=executable_edge + 0.01,
        executable_edge=executable_edge,
        confidence=0.8,
        effective_prob=0.6,
        effective_price=0.51,
        effective_edge=executable_edge,
        side="YES",
    )


def _insert_snapshot(conn: sqlite3.Connection, snapshot_id: str = None,
                     cycle_number: int = 0, bankroll: float = 1000.0,
                     signals_json: str = "[]") -> str:
    """Insert a minimal experiment_snapshot row."""
    snapshot_id = snapshot_id or uuid.uuid4().hex[:12]
    conn.execute(
        """INSERT OR IGNORE INTO experiment_snapshots
           (snapshot_id, cycle_number, signals_json, allocations_json,
            open_positions_json, bankroll, component_health_json,
            degradation_multiplier, created_at)
           VALUES (?,?,?,?,?,?,?,?,datetime('now'))""",
        (snapshot_id, cycle_number, signals_json, "{}", "[]",
         bankroll, "{}", 1.0),
    )
    conn.commit()
    return snapshot_id


def _insert_settled_decision(
    conn: sqlite3.Connection,
    book_id: str,
    season_id: int,
    *,
    decision: str = "ACCEPT",
    champion_decision: str = "ACCEPT",
    outcome: int = 1,
    executable_price: float = 0.6,
    size_usd: float = 50.0,
    champion_size_usd: float = 50.0,
    classification: str = "TRUE_ACCEPT",
    city: str = "NYC",
    target_date: str = "2026-06-01",
    opportunity_family: str = "NYC_2026-06-01",
    is_prospective: int = 0,
    snapshot_cycle: int = 0,
    would_have_pnl: float = 10.0,
) -> None:
    conn.execute(
        """INSERT INTO shadow_decisions
           (book_id, season_id, snapshot_id, snapshot_cycle, match_key,
            ticker, city, target_date, side, market_type, high_f,
            decision, reason, size_usd, executable_price,
            champion_decision, champion_reason, champion_size_usd,
            outcome, actual_high_f, would_have_pnl, classification,
            opportunity_family, is_prospective, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
        (
            book_id, season_id, "snap-test", snapshot_cycle, f"TKR|value_entry|YES",
            "TKR", city, target_date, "YES", "above", 75.0,
            decision, None, size_usd, executable_price,
            champion_decision, None, champion_size_usd,
            outcome, 76.0, would_have_pnl, classification,
            opportunity_family, is_prospective,
        ),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Tests: init and DB schema
# ---------------------------------------------------------------------------

class TestInitShadowTables:
    def test_tables_created(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        # Check all four tables exist
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        assert "league_seasons" in tables
        assert "shadow_books" in tables
        assert "shadow_decisions" in tables
        assert "promotion_ledger" in tables

    def test_idempotent(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        # Calling again should not raise
        init_shadow_tables(conn)

    def test_processed_at_column_added(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(experiment_snapshots)"
        ).fetchall()}
        assert "processed_at" in cols


# ---------------------------------------------------------------------------
# Tests: season management
# ---------------------------------------------------------------------------

class TestSeasonManagement:
    def test_create_new_season(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        assert season_id == 1

    def test_same_hash_returns_same_season(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        s1 = get_or_create_season(conn, "abc123", 0)
        s2 = get_or_create_season(conn, "abc123", 5)
        assert s1 == s2

    def test_different_hash_closes_old_season(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        s1 = get_or_create_season(conn, "abc123", 0)
        s2 = get_or_create_season(conn, "def456", 100)
        assert s2 != s1
        # Old season should be closed
        old = conn.execute(
            "SELECT status FROM league_seasons WHERE season_id=?", (s1,)
        ).fetchone()
        assert old[0] == "CLOSED"

    def test_close_season(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        s1 = get_or_create_season(conn, "abc123", 0)
        close_season(conn, s1, 99)
        row = conn.execute(
            "SELECT status, ended_at_cycle FROM league_seasons WHERE season_id=?", (s1,)
        ).fetchone()
        assert row[0] == "CLOSED"
        assert row[1] == 99


# ---------------------------------------------------------------------------
# Tests: ensure_shadow_books
# ---------------------------------------------------------------------------

class TestEnsureShadowBooks:
    def test_creates_all_registry_books(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        books = conn.execute(
            "SELECT id FROM shadow_books WHERE season_id=?", (season_id,)
        ).fetchall()
        book_ids = {b[0] for b in books}
        for entry in CHALLENGER_REGISTRY:
            assert entry["name"] in book_ids

    def test_idempotent(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 5)
        count = conn.execute(
            "SELECT COUNT(*) FROM shadow_books WHERE season_id=?", (season_id,)
        ).fetchone()[0]
        assert count == len(CHALLENGER_REGISTRY)

    def test_quarantine_lifted_after_epoch(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        # Manually quarantine a book in epoch 0
        conn.execute(
            "UPDATE shadow_books SET status='QUARANTINED', quarantined_until_epoch=0 WHERE id=? AND season_id=?",
            ("relaxed_city_limit", season_id),
        )
        conn.commit()
        # At epoch 1 (cycle >= EPOCH_CYCLES), quarantine should lift
        ensure_shadow_books(conn, season_id, "abc123", EPOCH_CYCLES + 1)
        status = conn.execute(
            "SELECT status FROM shadow_books WHERE id=? AND season_id=?",
            ("relaxed_city_limit", season_id),
        ).fetchone()[0]
        assert status == "ACTIVE"


# ---------------------------------------------------------------------------
# Tests: composite score
# ---------------------------------------------------------------------------

class TestCompositeScore:
    def test_identical_returns_near_zero(self):
        decisions = [
            {"decision": "ACCEPT", "would_have_pnl": 10.0, "outcome": 1, "classification": "TRUE_ACCEPT"}
            for _ in range(10)
        ]
        score = _composite_score(decisions, decisions)
        assert abs(score) < 0.01

    def test_better_challenger_positive(self):
        challenger = [
            {"decision": "ACCEPT", "would_have_pnl": 20.0, "outcome": 1, "classification": "TRUE_ACCEPT"}
            for _ in range(10)
        ]
        champion = [
            {"decision": "ACCEPT", "would_have_pnl": 5.0, "outcome": 1, "classification": "TRUE_ACCEPT"}
            for _ in range(10)
        ]
        score = _composite_score(challenger, champion)
        assert score > 0

    def test_worse_challenger_negative(self):
        challenger = [
            {"decision": "ACCEPT", "would_have_pnl": -10.0, "outcome": 0, "classification": "FALSE_ACCEPT"}
            for _ in range(10)
        ]
        champion = [
            {"decision": "ACCEPT", "would_have_pnl": 10.0, "outcome": 1, "classification": "TRUE_ACCEPT"}
            for _ in range(10)
        ]
        score = _composite_score(challenger, champion)
        assert score < 0

    def test_empty_decisions_no_crash(self):
        score = _composite_score([], [])
        assert isinstance(score, float)


# ---------------------------------------------------------------------------
# Tests: gate 1 (replay)
# ---------------------------------------------------------------------------

class TestGate1:
    def test_insufficient_settled_fails(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        # Insert fewer than MIN_SETTLED_REPLAY decisions
        book_id = "relaxed_city_limit"
        for i in range(MIN_SETTLED_REPLAY - 1):
            _insert_settled_decision(conn, book_id, season_id,
                                     opportunity_family=f"NYC_2026-06-0{(i%9)+1}")
        result = check_gate1_replay(conn, book_id)
        assert result["passed"] is False
        assert result["n"] < MIN_SETTLED_REPLAY

    def test_sufficient_winning_settled_passes(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # Insert winning decisions with enough margin
        for i in range(MIN_SETTLED_REPLAY + 5):
            # Challenger wins 30 each, champion wins 10 each
            _insert_settled_decision(
                conn, book_id, season_id,
                decision="ACCEPT", champion_decision="ACCEPT",
                outcome=1, executable_price=0.4,
                size_usd=50.0, champion_size_usd=50.0,
                classification="TRUE_ACCEPT",
                would_have_pnl=75.0,
                opportunity_family=f"NYC_2026-0{(i%9)+1}-01",
            )
        result = check_gate1_replay(conn, book_id)
        assert result["n"] >= MIN_SETTLED_REPLAY


# ---------------------------------------------------------------------------
# Tests: gate 2 (holdout)
# ---------------------------------------------------------------------------

class TestGate2:
    def test_insufficient_families_fails(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # Insert decisions with only 3 families (< MIN_HOLDOUT_FAMILIES)
        for i in range(30):
            _insert_settled_decision(
                conn, book_id, season_id,
                opportunity_family=f"NYC_2026-06-0{(i%3)+1}",
            )
        result = check_gate2_holdout(conn, book_id)
        assert result["passed"] is False
        assert "insufficient" in result.get("reason", "")

    def test_sufficient_families_runs(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # Insert decisions with 20 families
        for i in range(80):
            fam = f"NYC_2026-{(i % 20):02d}-01"
            _insert_settled_decision(conn, book_id, season_id, opportunity_family=fam)
        result = check_gate2_holdout(conn, book_id)
        # Should run (no "insufficient families" error)
        assert "passed" in result
        assert result.get("holdout_families", 0) > 0


# ---------------------------------------------------------------------------
# Tests: gate 3 (prospective)
# ---------------------------------------------------------------------------

class TestGate3:
    def test_insufficient_cycles_fails(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # Insert 5 prospective decisions across 3 cycles (< MIN_PROSPECTIVE_CYCLES)
        for i in range(5):
            _insert_settled_decision(
                conn, book_id, season_id,
                is_prospective=1, snapshot_cycle=i % 3,
            )
        result = check_gate3_prospective(conn, book_id)
        assert result["passed"] is False

    def test_no_prospective_decisions_fails(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        result = check_gate3_prospective(conn, book_id)
        assert result["passed"] is False


# ---------------------------------------------------------------------------
# Tests: gate 4 (stability)
# ---------------------------------------------------------------------------

class TestGate4:
    def test_book_not_found_fails(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        result = check_gate4_stability(conn, "nonexistent_book")
        assert result["passed"] is False
        assert "book not found" in result["vetoes"]

    def test_trade_collapse_veto(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # Champion accepts 100, challenger accepts 0 — trade collapse
        for i in range(100):
            _insert_settled_decision(
                conn, book_id, season_id,
                decision="REJECT", champion_decision="ACCEPT",
                classification="FALSE_REJECT",
                would_have_pnl=10.0,
            )
        result = check_gate4_stability(conn, book_id)
        assert "trade_collapse" in result["vetoes"]

    def test_clean_book_no_vetoes(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # Insert matching accept/win decisions for challenger and champion
        for i in range(20):
            _insert_settled_decision(
                conn, book_id, season_id,
                decision="ACCEPT", champion_decision="ACCEPT",
                outcome=1, classification="TRUE_ACCEPT",
                would_have_pnl=10.0,
            )
        # Update book counters to match
        conn.execute(
            "UPDATE shadow_books SET decisions_accepted=20, pnl_values_json=? WHERE id=? AND season_id=?",
            (json.dumps([10.0] * 20), book_id, season_id),
        )
        conn.commit()
        result = check_gate4_stability(conn, book_id)
        # Should not have trade_collapse veto
        assert "trade_collapse" not in result["vetoes"]


# ---------------------------------------------------------------------------
# Tests: context sanity
# ---------------------------------------------------------------------------

class TestContextSanity:
    def test_no_decisions_passes(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        result = check_context_sanity(conn, "any_book")
        assert result["passed"] is True
        assert result["failed_clusters"] == []

    def test_few_decisions_per_cluster_skipped(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # Insert only 3 decisions per cluster (< 5 threshold)
        for i in range(3):
            _insert_settled_decision(conn, book_id, season_id, city="NYC")
        result = check_context_sanity(conn, book_id)
        assert result["passed"] is True


# ---------------------------------------------------------------------------
# Tests: settle_shadow_decisions
# ---------------------------------------------------------------------------

class TestSettleShadowDecisions:
    def test_settles_matching_city_date(self, tmp_path):
        exp_conn = _make_exp_db(tmp_path)
        off_conn = _make_official_db(tmp_path)

        season_id = get_or_create_season(exp_conn, "abc123", 0)
        ensure_shadow_books(exp_conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"

        # Insert unsettled decision
        exp_conn.execute(
            """INSERT INTO shadow_decisions
               (book_id, season_id, snapshot_id, snapshot_cycle, match_key,
                ticker, city, target_date, side, market_type, high_f,
                decision, size_usd, executable_price,
                champion_decision, champion_size_usd, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
            (book_id, season_id, "snap1", 0, "TKR|v|YES",
             "TKR", "NYC", "2026-06-01", "YES", "above", 75.0,
             "ACCEPT", 50.0, 0.6, "ACCEPT", 50.0),
        )
        exp_conn.commit()

        # Insert settlement
        off_conn.execute(
            "INSERT INTO settlement_cache (city, target_date, actual_high_f, station, fetched_at) "
            "VALUES (?,?,?,?,datetime('now'))",
            ("NYC", "2026-06-01", 80.0, "KJFK"),
        )
        off_conn.commit()

        count = settle_shadow_decisions(exp_conn, off_conn)
        assert count == 1

        # Verify classification
        row = exp_conn.execute(
            "SELECT classification, would_have_pnl FROM shadow_decisions WHERE book_id=?",
            (book_id,),
        ).fetchone()
        assert row[0] == "TRUE_ACCEPT"  # actual 80 >= high_f 75, YES side wins
        assert row[1] > 0

    def test_no_settlement_skips(self, tmp_path):
        exp_conn = _make_exp_db(tmp_path)
        off_conn = _make_official_db(tmp_path)
        season_id = get_or_create_season(exp_conn, "abc123", 0)
        ensure_shadow_books(exp_conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        exp_conn.execute(
            """INSERT INTO shadow_decisions
               (book_id, season_id, snapshot_id, snapshot_cycle, match_key,
                ticker, city, target_date, side, market_type, high_f,
                decision, size_usd, executable_price,
                champion_decision, champion_size_usd, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
            (book_id, season_id, "snap1", 0, "TKR|v|YES",
             "TKR", "NYC", "2099-06-01", "YES", "above", 75.0,
             "ACCEPT", 50.0, 0.6, "ACCEPT", 50.0),
        )
        exp_conn.commit()
        count = settle_shadow_decisions(exp_conn, off_conn)
        assert count == 0


# ---------------------------------------------------------------------------
# Tests: promotion lifecycle
# ---------------------------------------------------------------------------

class TestPromotionLifecycle:
    def _setup_book_with_data(self, conn, season_id, book_id):
        """Set up a book with enough data to pass gate 1."""
        for i in range(MIN_SETTLED_REPLAY + 10):
            _insert_settled_decision(
                conn, book_id, season_id,
                decision="ACCEPT", champion_decision="ACCEPT",
                outcome=1, executable_price=0.4,
                size_usd=50.0, champion_size_usd=50.0,
                classification="TRUE_ACCEPT",
                would_have_pnl=75.0,
                opportunity_family=f"NYC_2026-{(i % 20):02d}-01",
            )
        # Update counters
        conn.execute(
            "UPDATE shadow_books SET decisions_accepted=?, settled_total=?, settled_won=?, "
            "pnl_values_json=? WHERE id=? AND season_id=?",
            (
                MIN_SETTLED_REPLAY + 10, MIN_SETTLED_REPLAY + 10, MIN_SETTLED_REPLAY + 10,
                json.dumps([75.0] * (MIN_SETTLED_REPLAY + 10)),
                book_id, season_id,
            ),
        )
        conn.commit()

    def test_propose_promotion_inserts_ledger(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        self._setup_book_with_data(conn, season_id, book_id)

        ledger_id = propose_promotion(conn, book_id, season_id)
        assert len(ledger_id) == 16

        ledger = conn.execute(
            "SELECT status, param_name FROM promotion_ledger WHERE id=?",
            (ledger_id,),
        ).fetchone()
        assert ledger[0] == "PROPOSED"
        assert ledger[1] == "max_positions_per_city"

    def test_propose_promotion_updates_book_status(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        self._setup_book_with_data(conn, season_id, book_id)

        propose_promotion(conn, book_id, season_id)
        status = conn.execute(
            "SELECT status FROM shadow_books WHERE id=? AND season_id=?",
            (book_id, season_id),
        ).fetchone()[0]
        assert status == "PROMOTION_PROPOSED"

    def test_apply_promotion_writes_override_file(self, tmp_path, monkeypatch):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        self._setup_book_with_data(conn, season_id, book_id)

        # Manually insert ledger with apply_at_season = season_id (already current)
        ledger_id = uuid.uuid4().hex[:16]
        conn.execute(
            """INSERT INTO promotion_ledger
               (id, season_id, book_id, param_name, old_value, new_value, champion_hash,
                status, proposed_at, apply_at_season)
               VALUES (?,?,?,?,?,?,?,'PROPOSED',datetime('now'),?)""",
            (ledger_id, season_id, book_id, "max_positions_per_city", 3, 5, "abc123", season_id),
        )
        conn.commit()

        # Monkeypatch OVERRIDE_FILE to use tmp_path
        override_path = tmp_path / "experiment_overrides.json"
        monkeypatch.setattr("experiments.shadow.OVERRIDE_FILE", override_path)

        apply_promotion(conn, ledger_id)

        assert override_path.exists()
        data = json.loads(override_path.read_text())
        assert data["param_name"] == "max_positions_per_city"
        assert data["value"] == 5

    def test_apply_promotion_wrong_status_raises(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)

        ledger_id = uuid.uuid4().hex[:16]
        conn.execute(
            """INSERT INTO promotion_ledger
               (id, season_id, book_id, param_name, old_value, new_value, champion_hash,
                status, proposed_at, apply_at_season)
               VALUES (?,?,?,?,?,?,?,'APPLIED',datetime('now'),?)""",
            (ledger_id, season_id, "relaxed_city_limit", "max_positions_per_city",
             3, 5, "abc123", season_id),
        )
        conn.commit()

        with pytest.raises(ValueError, match="APPLIED"):
            apply_promotion(conn, ledger_id)

    def test_emergency_revert_clears_override(self, tmp_path, monkeypatch):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)

        ledger_id = uuid.uuid4().hex[:16]
        conn.execute(
            """INSERT INTO promotion_ledger
               (id, season_id, book_id, param_name, old_value, new_value, champion_hash,
                status, proposed_at, apply_at_season)
               VALUES (?,?,?,?,?,?,?,'APPLIED',datetime('now'),?)""",
            (ledger_id, season_id, "relaxed_city_limit", "max_positions_per_city",
             3, 5, "abc123", season_id),
        )
        conn.commit()

        override_path = tmp_path / "experiment_overrides.json"
        override_path.write_text(json.dumps({"param_name": "max_positions_per_city", "value": 5}))
        monkeypatch.setattr("experiments.shadow.OVERRIDE_FILE", override_path)

        emergency_revert(conn, ledger_id, "test_revert")

        data = json.loads(override_path.read_text())
        assert data == {}

        ledger = conn.execute(
            "SELECT status, revert_reason FROM promotion_ledger WHERE id=?",
            (ledger_id,),
        ).fetchone()
        assert ledger[0] == "EMERGENCY_REVERTED"
        assert ledger[1] == "test_revert"


# ---------------------------------------------------------------------------
# Tests: load_champion_override
# ---------------------------------------------------------------------------

class TestLoadChampionOverride:
    def test_missing_file_returns_empty(self, tmp_path, monkeypatch):
        override_path = tmp_path / "missing.json"
        monkeypatch.setattr("experiments.shadow.OVERRIDE_FILE", override_path)
        result = load_champion_override()
        assert result == {}

    def test_empty_file_returns_empty(self, tmp_path, monkeypatch):
        override_path = tmp_path / "experiment_overrides.json"
        override_path.write_text("{}")
        monkeypatch.setattr("experiments.shadow.OVERRIDE_FILE", override_path)
        result = load_champion_override()
        assert result == {}

    def test_uncontrolled_param_returns_empty(self, tmp_path, monkeypatch):
        override_path = tmp_path / "experiment_overrides.json"
        override_path.write_text(json.dumps({"param_name": "base_std_f", "value": 2.0}))
        monkeypatch.setattr("experiments.shadow.OVERRIDE_FILE", override_path)
        result = load_champion_override()
        assert result == {}

    def test_valid_controlled_param_returns_dict(self, tmp_path, monkeypatch):
        override_path = tmp_path / "experiment_overrides.json"
        override_path.write_text(json.dumps({
            "param_name": "max_positions_per_city",
            "value": 5,
        }))
        monkeypatch.setattr("experiments.shadow.OVERRIDE_FILE", override_path)
        result = load_champion_override()
        assert result == {"max_positions_per_city": 5}

    def test_feedback_disabled_returns_empty(self, tmp_path, monkeypatch):
        override_path = tmp_path / "experiment_overrides.json"
        override_path.write_text(json.dumps({
            "param_name": "max_positions_per_city",
            "value": 5,
        }))
        monkeypatch.setattr("experiments.shadow.OVERRIDE_FILE", override_path)
        monkeypatch.setenv("EXPERIMENT_FEEDBACK_ENABLED", "0")
        result = load_champion_override()
        assert result == {}

    def test_corrupt_file_returns_empty(self, tmp_path, monkeypatch):
        override_path = tmp_path / "experiment_overrides.json"
        override_path.write_text("not valid json {{")
        monkeypatch.setattr("experiments.shadow.OVERRIDE_FILE", override_path)
        result = load_champion_override()
        assert result == {}


# ---------------------------------------------------------------------------
# Tests: compute_effective_champion
# ---------------------------------------------------------------------------

class TestComputeEffectiveChampion:
    def test_returns_params_with_paper_overrides(self, tmp_path):
        off_conn = _make_official_db(tmp_path)
        champion = compute_effective_champion(off_conn)
        # Paper overrides should be applied
        assert champion.eff_price_min == 0.15
        assert champion.eff_price_max == 0.85
        assert champion.max_positions_per_city == 5  # from PAPER_PARAMS_OVERRIDES
        assert isinstance(champion, Params)

    def test_no_promoted_params_table_handled(self, tmp_path):
        off_conn = _make_official_db(tmp_path)
        # No promoted_params table — should not raise
        champion = compute_effective_champion(off_conn)
        assert champion is not None


# ---------------------------------------------------------------------------
# Tests: helper internals
# ---------------------------------------------------------------------------

class TestHelpers:
    def test_get_current_epoch(self):
        assert _get_current_epoch(0) == 0
        assert _get_current_epoch(EPOCH_CYCLES - 1) == 0
        assert _get_current_epoch(EPOCH_CYCLES) == 1
        assert _get_current_epoch(EPOCH_CYCLES * 2) == 2

    def test_extract_champion_pnls_accept_win(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # ACCEPT, price=0.5, size=50, won=True → pnl = 50*(1/0.5 - 1) = 50
        _insert_settled_decision(
            conn, book_id, season_id,
            champion_decision="ACCEPT",
            outcome=1,
            executable_price=0.5,
            champion_size_usd=50.0,
            classification="TRUE_ACCEPT",
        )
        pnls = _extract_champion_pnls(conn, book_id)
        assert len(pnls) == 1
        assert abs(pnls[0] - 50.0) < 0.01

    def test_extract_champion_pnls_accept_loss(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        _insert_settled_decision(
            conn, book_id, season_id,
            champion_decision="ACCEPT",
            outcome=0,
            executable_price=0.5,
            champion_size_usd=50.0,
            classification="FALSE_ACCEPT",
            would_have_pnl=-50.0,
        )
        pnls = _extract_champion_pnls(conn, book_id)
        assert len(pnls) == 1
        assert abs(pnls[0] - (-50.0)) < 0.01

    def test_is_feedback_enabled_default(self, monkeypatch):
        monkeypatch.delenv("EXPERIMENT_FEEDBACK_ENABLED", raising=False)
        assert is_feedback_enabled() is True

    def test_is_feedback_disabled_env(self, monkeypatch):
        monkeypatch.setenv("EXPERIMENT_FEEDBACK_ENABLED", "0")
        assert is_feedback_enabled() is False

    def test_experiment_controlled_params_immutable(self):
        # Verify the controlled params set is correct
        assert "max_positions_per_city" in EXPERIMENT_CONTROLLED_PARAMS
        assert "round_trip_safety_factor" in EXPERIMENT_CONTROLLED_PARAMS
        assert "max_portfolio_var95_pct" in EXPERIMENT_CONTROLLED_PARAMS
        # base_std_f is NOT controlled
        assert "base_std_f" not in EXPERIMENT_CONTROLLED_PARAMS

    def test_challenger_registry_has_all_params(self):
        params_in_registry = {e["param"] for e in CHALLENGER_REGISTRY}
        assert params_in_registry == EXPERIMENT_CONTROLLED_PARAMS


# ---------------------------------------------------------------------------
# Tests: promotion eligibility
# ---------------------------------------------------------------------------

class TestPromotionEligibility:
    def test_not_in_proposal_window(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        # cycle 0 is NOT in proposal window (needs cycle >= EPOCH_CYCLES - 5)
        result = check_promotion_eligibility(conn, "relaxed_city_limit", 0, season_id)
        assert result["eligible"] is False
        assert "proposal window" in result["reason_if_not"]

    def test_in_proposal_window_but_gates_fail(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        # Put cycle at proposal window
        cycle = EPOCH_CYCLES - 1
        result = check_promotion_eligibility(conn, "relaxed_city_limit", cycle, season_id)
        # Gates will fail due to insufficient data
        assert result["eligible"] is False


# ---------------------------------------------------------------------------
# Tests: diversity gate (gate 6)
# ---------------------------------------------------------------------------

class TestDiversityGate:
    def test_no_decisions_fails(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        result = check_diversity(conn, "some_book")
        assert result["passed"] is False
        assert result["reason"] == "no_settled_decisions"

    def test_diversity_pass(self, tmp_path):
        """50 decisions across 6 cities, 4 clusters, 12 wins, 8 losses → passes."""
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # Cities spanning 4 clusters:
        #   northeast: NYC, BOS  |  west_us: LA  |  central_us: CHI  |  southeast: MIA  |  east_asia: TYO
        cities_cycle = ["NYC", "BOS", "LA", "CHI", "MIA", "TYO"]
        for i in range(50):
            city = cities_cycle[i % len(cities_cycle)]
            if i < 12:
                classification = "TRUE_ACCEPT"
            elif i < 20:
                classification = "FALSE_ACCEPT"
            else:
                classification = "TRUE_REJECT"
            _insert_settled_decision(conn, book_id, season_id, city=city,
                                     classification=classification,
                                     opportunity_family=f"{city}_2026-06-{(i%28)+1:02d}")
        result = check_diversity(conn, book_id)
        assert result["passed"] is True
        assert result["unique_cities"] >= MIN_UNIQUE_CITIES
        assert result["unique_clusters"] >= MIN_UNIQUE_CLUSTERS
        assert result["wins"] >= MIN_WINS
        assert result["losses"] >= MIN_LOSSES

    def test_diversity_fail_cities(self, tmp_path):
        """50 decisions from only NYC + LA → fails unique cities check."""
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        for i in range(50):
            city = "NYC" if i % 2 == 0 else "LA"
            cls = "TRUE_ACCEPT" if i < 15 else ("FALSE_ACCEPT" if i < 22 else "TRUE_REJECT")
            _insert_settled_decision(conn, book_id, season_id, city=city,
                                     classification=cls,
                                     opportunity_family=f"{city}_2026-06-{(i%28)+1:02d}")
        result = check_diversity(conn, book_id)
        assert result["passed"] is False
        assert result["unique_cities"] < MIN_UNIQUE_CITIES

    def test_diversity_fail_clusters(self, tmp_path):
        """50 decisions from NYC, BOS, DC, PHI, TOR (5 cities, all northeast) → fails clusters."""
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        ne_cities = ["NYC", "BOS", "DC", "PHI", "TOR"]
        for i in range(50):
            city = ne_cities[i % len(ne_cities)]
            cls = "TRUE_ACCEPT" if i < 15 else ("FALSE_ACCEPT" if i < 22 else "TRUE_REJECT")
            _insert_settled_decision(conn, book_id, season_id, city=city,
                                     classification=cls,
                                     opportunity_family=f"{city}_2026-06-{(i%28)+1:02d}")
        result = check_diversity(conn, book_id)
        assert result["passed"] is False
        assert result["unique_cities"] >= MIN_UNIQUE_CITIES
        assert result["unique_clusters"] < MIN_UNIQUE_CLUSTERS

    def test_diversity_fail_no_losses(self, tmp_path):
        """50 decisions, all TRUE_ACCEPT → fails MIN_LOSSES check."""
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        cities_cycle = ["NYC", "BOS", "LA", "CHI", "MIA", "TYO"]
        for i in range(50):
            city = cities_cycle[i % len(cities_cycle)]
            _insert_settled_decision(conn, book_id, season_id, city=city,
                                     classification="TRUE_ACCEPT",
                                     opportunity_family=f"{city}_2026-06-{(i%28)+1:02d}")
        result = check_diversity(conn, book_id)
        assert result["passed"] is False
        assert result["losses"] < MIN_LOSSES

    def test_diversity_blocks_promotion(self, tmp_path):
        """All other gates fail and only 3 cities → not eligible."""
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # Insert decisions with only 3 cities (fails diversity)
        for i in range(20):
            city = ["NYC", "LA", "CHI"][i % 3]
            _insert_settled_decision(conn, book_id, season_id, city=city,
                                     classification="TRUE_ACCEPT",
                                     opportunity_family=f"{city}_2026-06-{(i%28)+1:02d}")
        cycle = EPOCH_CYCLES - 1
        result = check_promotion_eligibility(conn, book_id, cycle, season_id)
        assert result["eligible"] is False
        # Diversity gate should be present and failed
        assert "diversity" in result["gates"]
        assert result["gates"]["diversity"]["passed"] is False

    def test_diversity_realistic_pass(self, tmp_path):
        """Realistic week of data: 8+ cities, 4+ clusters, many wins and losses → passes."""
        conn = _make_exp_db(tmp_path)
        season_id = get_or_create_season(conn, "abc123", 0)
        ensure_shadow_books(conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"
        # 8 cities across 5 clusters
        cities = ["NYC", "BOS", "LA", "SF", "CHI", "MIA", "TYO", "LON"]
        for i in range(80):
            city = cities[i % len(cities)]
            if i < 20:
                cls = "TRUE_ACCEPT"
            elif i < 30:
                cls = "FALSE_ACCEPT"
            elif i < 60:
                cls = "TRUE_REJECT"
            else:
                cls = "FALSE_REJECT"
            _insert_settled_decision(conn, book_id, season_id, city=city,
                                     classification=cls,
                                     opportunity_family=f"{city}_2026-06-{(i%28)+1:02d}")
        result = check_diversity(conn, book_id)
        assert result["passed"] is True
        assert result["unique_cities"] >= 5
        assert result["unique_clusters"] >= 3
        assert result["wins"] >= MIN_WINS
        assert result["losses"] >= MIN_LOSSES


# ---------------------------------------------------------------------------
# Tests: Dormant challenger logic
# ---------------------------------------------------------------------------

class TestDormantChallengers:
    def _setup(self, tmp_path):
        conn = _make_exp_db(tmp_path)
        params = Params()
        season_id = get_or_create_season(conn, "hash-dormant", current_cycle=0)
        # Insert a single book directly so we control snapshots_evaluated
        book_id = "relaxed_city_limit"
        conn.execute(
            """INSERT OR IGNORE INTO shadow_books
               (id, season_id, param_name, param_value, champion_params_hash,
                status, prospective_start_cycle, snapshots_evaluated, started_at)
               VALUES (?,?,?,?,?,'ACTIVE',?,?,datetime('now'))""",
            (book_id, season_id, "max_positions_per_city", 5, "hash-dormant", 0, 0),
        )
        conn.commit()
        return conn, params, season_id, book_id

    def test_dormant_after_zero_diffs(self, tmp_path):
        """Book with 20+ snapshots and 0 decision diffs gets marked DORMANT."""
        conn, params, season_id, book_id = self._setup(tmp_path)

        # Pre-insert 24 decisions where decision == champion_decision (no diffs)
        for i in range(24):
            conn.execute(
                """INSERT INTO shadow_decisions
                   (book_id, season_id, snapshot_id, snapshot_cycle, match_key,
                    ticker, city, target_date, side, market_type, high_f,
                    decision, champion_decision, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
                (book_id, season_id, f"snap-{i}", i, f"TKR|value_entry|YES",
                 "TKR", "NYC", "2026-06-01", "YES", "above", 75.0,
                 "ACCEPT", "ACCEPT"),  # decision == champion_decision
            )
        # Set snapshots_evaluated = 19 so the next eval brings it to 20
        conn.execute(
            "UPDATE shadow_books SET snapshots_evaluated=19 WHERE id=? AND season_id=?",
            (book_id, season_id),
        )
        conn.commit()

        # Call evaluate with an empty-signals snapshot (no new decisions added)
        snap_id = _insert_snapshot(conn, cycle_number=20)
        snap_row = dict(conn.execute(
            "SELECT * FROM experiment_snapshots WHERE snapshot_id=?", (snap_id,)
        ).fetchone())
        evaluate_snapshot_for_books(conn, snap_row, params, season_id)

        status = conn.execute(
            "SELECT status, snapshots_evaluated FROM shadow_books WHERE id=? AND season_id=?",
            (book_id, season_id),
        ).fetchone()
        assert status[0] == "DORMANT", f"Expected DORMANT, got {status[0]}"
        assert status[1] == 20

    def test_dormant_skipped(self, tmp_path):
        """DORMANT book is not evaluated (snapshots_evaluated does not increase)."""
        conn, params, season_id, book_id = self._setup(tmp_path)

        # Mark as DORMANT with 25 snapshots already counted
        conn.execute(
            "UPDATE shadow_books SET status='DORMANT', snapshots_evaluated=25 "
            "WHERE id=? AND season_id=?",
            (book_id, season_id),
        )
        conn.commit()

        snap_id = _insert_snapshot(conn, cycle_number=26)
        snap_row = dict(conn.execute(
            "SELECT * FROM experiment_snapshots WHERE snapshot_id=?", (snap_id,)
        ).fetchone())
        evaluate_snapshot_for_books(conn, snap_row, params, season_id)

        status = conn.execute(
            "SELECT status, snapshots_evaluated FROM shadow_books WHERE id=? AND season_id=?",
            (book_id, season_id),
        ).fetchone()
        assert status[0] == "DORMANT"
        assert status[1] == 25, "DORMANT book should not have its counter incremented"


# ---------------------------------------------------------------------------
# Tests: REJECT PnL invariant regression (guards against $3M PnL bug)
# ---------------------------------------------------------------------------

def _insert_unsettled(exp_conn, book_id, season_id, *, decision, executable_price, size_usd,
                      city="NYC", target_date="2026-06-01"):
    exp_conn.execute(
        """INSERT INTO shadow_decisions
           (book_id, season_id, snapshot_id, snapshot_cycle, match_key,
            ticker, city, target_date, side, market_type, high_f,
            decision, size_usd, executable_price,
            champion_decision, champion_size_usd, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
        (book_id, season_id, "snap-reg", 0, "TKR|v|YES",
         "TKR", city, target_date, "YES", "above", 75.0,
         decision, size_usd, executable_price, "ACCEPT", size_usd),
    )
    exp_conn.commit()


class TestRejectPnLInvariant:
    def test_reject_pnl_always_zero(self, tmp_path):
        """All REJECT decisions must have would_have_pnl == 0.0 after settlement."""
        exp_conn = _make_exp_db(tmp_path)
        off_conn = _make_official_db(tmp_path)

        season_id = get_or_create_season(exp_conn, "abc123", 0)
        ensure_shadow_books(exp_conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"

        off_conn.execute(
            "INSERT INTO settlement_cache (city, target_date, actual_high_f, station, fetched_at) "
            "VALUES (?,?,?,?,datetime('now'))",
            ("NYC", "2026-06-01", 80.0, "KJFK"),
        )
        off_conn.commit()

        # One ACCEPT and one REJECT, both for the same market
        _insert_unsettled(exp_conn, book_id, season_id, decision="ACCEPT",
                          executable_price=0.60, size_usd=50.0)
        _insert_unsettled(exp_conn, book_id, season_id, decision="REJECT",
                          executable_price=0.05, size_usd=50.0,
                          target_date="2026-06-01")  # dup key — different snap
        # Insert reject with different match key to avoid conflict
        exp_conn.execute(
            """INSERT INTO shadow_decisions
               (book_id, season_id, snapshot_id, snapshot_cycle, match_key,
                ticker, city, target_date, side, market_type, high_f,
                decision, size_usd, executable_price,
                champion_decision, champion_size_usd, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
            (book_id, season_id, "snap-rej", 0, "TKR|v|NO",
             "TKR", "NYC", "2026-06-01", "NO", "above", 75.0,
             "REJECT", 50.0, 0.05, "ACCEPT", 50.0),
        )
        exp_conn.commit()

        settle_shadow_decisions(exp_conn, off_conn)

        # Verify: ALL REJECT rows have would_have_pnl == 0.0
        reject_rows = exp_conn.execute(
            "SELECT would_have_pnl, classification FROM shadow_decisions "
            "WHERE decision='REJECT' AND classification IS NOT NULL"
        ).fetchall()
        assert len(reject_rows) > 0, "Expected at least one settled REJECT"
        for row in reject_rows:
            assert row[0] == 0.0, f"REJECT row has non-zero pnl: {row[0]} (class={row[1]})"

        # Verify: ACCEPT rows have non-zero pnl (actual 80 >= high_f 75, YES wins)
        accept_rows = exp_conn.execute(
            "SELECT would_have_pnl FROM shadow_decisions "
            "WHERE decision='ACCEPT' AND classification IS NOT NULL"
        ).fetchall()
        assert len(accept_rows) > 0
        for row in accept_rows:
            assert row[0] != 0.0, "ACCEPT TRUE_ACCEPT row should have non-zero pnl"

    def test_pnl_cap_enforced(self, tmp_path):
        """Cap: executable_price=0.01, size_usd=50 → raw_pnl=50*(1/0.01-1)=4950, capped to max(50*3,200)=200."""
        exp_conn = _make_exp_db(tmp_path)
        off_conn = _make_official_db(tmp_path)

        season_id = get_or_create_season(exp_conn, "abc123", 0)
        ensure_shadow_books(exp_conn, season_id, "abc123", 0)
        book_id = "relaxed_city_limit"

        off_conn.execute(
            "INSERT INTO settlement_cache (city, target_date, actual_high_f, station, fetched_at) "
            "VALUES (?,?,?,?,datetime('now'))",
            ("NYC", "2026-06-01", 80.0, "KJFK"),
        )
        off_conn.commit()

        # ACCEPT, price=0.01, size=50 → raw_pnl = 50*(100-1) = 4950, capped at max(150, 200) = 200
        _insert_unsettled(exp_conn, book_id, season_id, decision="ACCEPT",
                          executable_price=0.01, size_usd=50.0)
        settle_shadow_decisions(exp_conn, off_conn)

        row = exp_conn.execute(
            "SELECT would_have_pnl, classification FROM shadow_decisions WHERE classification IS NOT NULL"
        ).fetchone()
        assert row is not None
        assert row[1] == "TRUE_ACCEPT"
        assert row[0] == 200.0, f"Expected capped pnl=200, got {row[0]}"


# ---------------------------------------------------------------------------
# Tests: Settlement correctness — all 12 market_type × side × outcome combinations
# ---------------------------------------------------------------------------

def test_settlement_all_market_types(tmp_path):
    """
    Exhaustive settlement correctness test covering all 12 combinations:
    3 market_types (above, below, band) × 2 sides (YES, NO) × 2 outcomes (won, lost).

    high_f = 75.0 in all cases.
    actual_won  = 80.0  → above: 80>=75 YES wins; below: 80>75 YES loses; band: 80>75 YES loses
    actual_lost = 70.0  → above: 70<75 YES loses; below: 70<=75 YES wins; band: 70<=75 YES wins
    """
    exp_conn = _make_exp_db(tmp_path)
    off_conn = _make_official_db(tmp_path)

    season_id = get_or_create_season(exp_conn, "abc123", 0)
    ensure_shadow_books(exp_conn, season_id, "abc123", 0)
    book_id = "relaxed_city_limit"

    HIGH_F = 75.0
    ACTUAL_HIGH = 80.0   # above high_f → YES wins for "above", YES loses for "below"/"band"
    ACTUAL_LOW  = 70.0   # below high_f → YES loses for "above", YES wins for "below"/"band"

    # (market_type, side, actual, expected_classification)
    cases = [
        # above
        ("above", "YES", ACTUAL_HIGH, "TRUE_ACCEPT"),   # 80>=75, YES → won
        ("above", "YES", ACTUAL_LOW,  "FALSE_ACCEPT"),  # 70<75,  YES → lost
        ("above", "NO",  ACTUAL_LOW,  "TRUE_ACCEPT"),   # 70<75,  NO  → YES lost → NO won
        ("above", "NO",  ACTUAL_HIGH, "FALSE_ACCEPT"),  # 80>=75, NO  → YES won  → NO lost
        # below
        ("below", "YES", ACTUAL_LOW,  "TRUE_ACCEPT"),   # 70<=75, YES → won
        ("below", "YES", ACTUAL_HIGH, "FALSE_ACCEPT"),  # 80>75,  YES → lost
        ("below", "NO",  ACTUAL_HIGH, "TRUE_ACCEPT"),   # 80>75,  NO  → YES lost → NO won
        ("below", "NO",  ACTUAL_LOW,  "FALSE_ACCEPT"),  # 70<=75, NO  → YES won  → NO lost
        # band (simplified: yes_won = actual <= high_f)
        ("band",  "YES", ACTUAL_LOW,  "TRUE_ACCEPT"),   # 70<=75, YES → won
        ("band",  "YES", ACTUAL_HIGH, "FALSE_ACCEPT"),  # 80>75,  YES → lost
        ("band",  "NO",  ACTUAL_HIGH, "TRUE_ACCEPT"),   # 80>75,  NO  → YES lost → NO won
        ("band",  "NO",  ACTUAL_LOW,  "FALSE_ACCEPT"),  # 70<=75, NO  → YES won  → NO lost
    ]

    for i, (market_type, side, actual, expected_cls) in enumerate(cases):
        city = f"CITY{i:02d}"
        target_date = f"2026-07-{i+1:02d}"

        # Insert settlement
        off_conn.execute(
            "INSERT INTO settlement_cache (city, target_date, actual_high_f, station, fetched_at) "
            "VALUES (?,?,?,?,datetime('now'))",
            (city, target_date, actual, "KXXX"),
        )

        # Insert unsettled ACCEPT decision
        exp_conn.execute(
            """INSERT INTO shadow_decisions
               (book_id, season_id, snapshot_id, snapshot_cycle, match_key,
                ticker, city, target_date, side, market_type, high_f,
                decision, size_usd, executable_price,
                champion_decision, champion_size_usd, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
            (book_id, season_id, f"snap-all-{i}", 0, f"TKR|v|{side}",
             "TKR", city, target_date, side, market_type, HIGH_F,
             "ACCEPT", 50.0, 0.60, "ACCEPT", 50.0),
        )

    off_conn.commit()
    exp_conn.commit()

    count = settle_shadow_decisions(exp_conn, off_conn)
    assert count == 12, f"Expected 12 settlements, got {count}"

    errors = []
    for i, (market_type, side, actual, expected_cls) in enumerate(cases):
        city = f"CITY{i:02d}"
        target_date = f"2026-07-{i+1:02d}"
        row = exp_conn.execute(
            "SELECT classification FROM shadow_decisions WHERE city=? AND target_date=?",
            (city, target_date),
        ).fetchone()
        assert row is not None, f"Case {i} not settled"
        if row[0] != expected_cls:
            errors.append(
                f"Case {i}: {market_type}/{side}/actual={actual} → expected {expected_cls}, got {row[0]}"
            )

    assert not errors, "Settlement classification errors:\n" + "\n".join(errors)
