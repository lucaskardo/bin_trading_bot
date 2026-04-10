"""Tests for brain.py Step 1b: current_price matching via _run_step1b_price_update."""
import sqlite3
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from state.db import init_db
from shared.params import Params


def _make_brain(conn):
    """Create a minimal Brain instance for testing Step 1b."""
    from execution.exchange_executor import PaperExecutor
    from strategy_router.brain import Brain

    p = Params()
    brain = Brain(conn=conn, params=p, dry_run=True, executor=PaperExecutor(), paper_mode=True)
    return brain


def _insert_position(conn, pos_id, ticker, market_id=None, entry_price=0.40):
    """Insert a minimal open position."""
    conn.execute(
        """INSERT INTO positions
           (id, prediction_id, strategy_name, market_id, ticker, city, target_date,
            side, size_usd, entry_price, status, opened_at)
           VALUES (?,NULL,'value_entry',?,?,'NYC','2099-01-01',
                   'YES',100.0,?,'OPENED',datetime('now'))""",
        (pos_id, market_id or ticker, ticker, entry_price),
    )
    conn.commit()


class TestCurrentPriceMatchByTicker:
    def test_current_price_match_by_ticker(self, tmp_path):
        """Position and market share ticker → price updates."""
        db = tmp_path / "test.db"
        conn = init_db(db)
        conn.execute("PRAGMA foreign_keys = OFF")

        _insert_position(conn, 1, "TICKER_A", entry_price=0.40)

        brain = _make_brain(conn)
        markets = [{"id": "TICKER_A", "ticker": "TICKER_A", "market_price": 0.45}]
        positions = [{"id": 1, "ticker": "TICKER_A", "market_id": "TICKER_A"}]

        count = brain._run_step1b_price_update(markets, positions)

        assert count == 1
        row = conn.execute("SELECT current_price FROM positions WHERE id=1").fetchone()
        assert row["current_price"] == pytest.approx(0.45, abs=0.001)

    def test_no_update_when_no_matching_ticker(self, tmp_path):
        """Position ticker not in markets → current_price stays NULL."""
        db = tmp_path / "test.db"
        conn = init_db(db)
        conn.execute("PRAGMA foreign_keys = OFF")

        _insert_position(conn, 1, "TICKER_A", entry_price=0.40)

        brain = _make_brain(conn)
        markets = [{"id": "TICKER_Z", "ticker": "TICKER_Z", "market_price": 0.55}]
        positions = [{"id": 1, "ticker": "TICKER_A", "market_id": "TICKER_A"}]

        count = brain._run_step1b_price_update(markets, positions)

        assert count == 0
        row = conn.execute("SELECT current_price FROM positions WHERE id=1").fetchone()
        assert row["current_price"] is None


class TestCurrentPriceMatchByConditionId:
    def test_current_price_match_by_condition_id(self, tmp_path):
        """Position.market_id matches market.id (ticker differs) → price updates."""
        db = tmp_path / "test.db"
        conn = init_db(db)
        conn.execute("PRAGMA foreign_keys = OFF")

        # Position has ticker='TICKER_X' but market_id='CID1'
        _insert_position(conn, 2, "TICKER_X", market_id="CID1", entry_price=0.40)

        brain = _make_brain(conn)
        # Market has id='CID1' but ticker='TICKER_Y' (doesn't match position ticker)
        markets = [{"id": "CID1", "condition_id": "CID1", "ticker": "TICKER_Y", "market_price": 0.55}]
        positions = [{"id": 2, "ticker": "TICKER_X", "market_id": "CID1"}]

        count = brain._run_step1b_price_update(markets, positions)

        assert count == 1
        row = conn.execute("SELECT current_price FROM positions WHERE id=2").fetchone()
        assert row["current_price"] == pytest.approx(0.55, abs=0.001)

    def test_ticker_takes_priority_over_condition_id(self, tmp_path):
        """When both ticker and market_id could match, ticker wins (checked first)."""
        db = tmp_path / "test.db"
        conn = init_db(db)
        conn.execute("PRAGMA foreign_keys = OFF")

        _insert_position(conn, 3, "TICKER_A", market_id="CID_A", entry_price=0.40)

        brain = _make_brain(conn)
        # ticker match → 0.60, condition_id match → 0.70
        markets = [
            {"id": "CID_A", "condition_id": "CID_A", "ticker": "TICKER_A", "market_price": 0.60},
            {"id": "CID_A_2", "condition_id": "CID_A", "ticker": "OTHER", "market_price": 0.70},
        ]
        positions = [{"id": 3, "ticker": "TICKER_A", "market_id": "CID_A"}]

        count = brain._run_step1b_price_update(markets, positions)

        assert count == 1
        row = conn.execute("SELECT current_price FROM positions WHERE id=3").fetchone()
        # ticker lookup fires first → 0.60
        assert row["current_price"] == pytest.approx(0.60, abs=0.001)


class TestCurrentPriceNoDoubleUpdate:
    def test_no_double_update_when_both_match(self, tmp_path):
        """Position matches by both ticker and condition_id → updated exactly once."""
        db = tmp_path / "test.db"
        conn = init_db(db)
        conn.execute("PRAGMA foreign_keys = OFF")

        _insert_position(conn, 3, "BOTH_MATCH", market_id="BOTH_MATCH", entry_price=0.40)

        brain = _make_brain(conn)
        markets = [
            {
                "id": "BOTH_MATCH",
                "condition_id": "BOTH_MATCH",
                "ticker": "BOTH_MATCH",
                "market_price": 0.60,
            }
        ]
        positions = [{"id": 3, "ticker": "BOTH_MATCH", "market_id": "BOTH_MATCH"}]

        updates = brain._run_step1b_price_update(markets, positions)

        assert updates == 1  # updated exactly once
        row = conn.execute("SELECT current_price FROM positions WHERE id=3").fetchone()
        assert row["current_price"] == pytest.approx(0.60, abs=0.001)

    def test_same_position_in_list_twice_updated_once(self, tmp_path):
        """If the same pos_id appears twice in the positions list, still updates once."""
        db = tmp_path / "test.db"
        conn = init_db(db)
        conn.execute("PRAGMA foreign_keys = OFF")

        _insert_position(conn, 5, "TICKER_B", entry_price=0.40)

        brain = _make_brain(conn)
        markets = [{"id": "TICKER_B", "ticker": "TICKER_B", "market_price": 0.65}]
        # Duplicate entry in positions list
        positions = [
            {"id": 5, "ticker": "TICKER_B", "market_id": "TICKER_B"},
            {"id": 5, "ticker": "TICKER_B", "market_id": "TICKER_B"},
        ]

        updates = brain._run_step1b_price_update(markets, positions)

        assert updates == 1
        row = conn.execute("SELECT current_price FROM positions WHERE id=5").fetchone()
        assert row["current_price"] == pytest.approx(0.65, abs=0.001)

    def test_multiple_positions_updated_independently(self, tmp_path):
        """Multiple distinct positions each get correct price."""
        db = tmp_path / "test.db"
        conn = init_db(db)
        conn.execute("PRAGMA foreign_keys = OFF")

        _insert_position(conn, 10, "TICKER_P", entry_price=0.30)
        _insert_position(conn, 11, "TICKER_Q", entry_price=0.50)

        brain = _make_brain(conn)
        markets = [
            {"id": "TICKER_P", "ticker": "TICKER_P", "market_price": 0.35},
            {"id": "TICKER_Q", "ticker": "TICKER_Q", "market_price": 0.55},
        ]
        positions = [
            {"id": 10, "ticker": "TICKER_P", "market_id": "TICKER_P"},
            {"id": 11, "ticker": "TICKER_Q", "market_id": "TICKER_Q"},
        ]

        updates = brain._run_step1b_price_update(markets, positions)

        assert updates == 2
        row10 = conn.execute("SELECT current_price FROM positions WHERE id=10").fetchone()
        row11 = conn.execute("SELECT current_price FROM positions WHERE id=11").fetchone()
        assert row10["current_price"] == pytest.approx(0.35, abs=0.001)
        assert row11["current_price"] == pytest.approx(0.55, abs=0.001)
