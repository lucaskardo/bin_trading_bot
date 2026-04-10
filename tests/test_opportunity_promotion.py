"""Tests for opportunity/promotion.py — Phase 4."""
import pytest
from datetime import datetime, timezone

from opportunity.types import StrategyStage
from opportunity.promotion import PromotionLadder


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------

@pytest.fixture()
def conn():
    from state.db import init_db
    import tempfile, pathlib
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        path = pathlib.Path(f.name)
    c = init_db(path)
    yield c
    c.close()
    try:
        path.unlink()
    except Exception:
        pass


def _now():
    return datetime.now(timezone.utc).isoformat()


def _insert_audit(conn, source, n, policy="SHADOW_ONLY", edge=0.05):
    """Insert n opportunity_audit rows for a given source."""
    for i in range(n):
        conn.execute(
            """INSERT INTO opportunity_audit
               (cycle_number, timestamp, source, market_id, city, side,
                predicted_edge, confidence, epistemic_uncertainty,
                policy_decision, tier, approved_size_usd)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (i, _now(), source, f"mkt-{i}", "NYC", "YES",
             edge, 0.7, 0.05, policy, None, None),
        )
    conn.commit()


def _get_stage(conn, name) -> str:
    row = conn.execute("SELECT stage FROM sidecar_stages WHERE name=?", (name,)).fetchone()
    return row[0] if row else "SHADOW"


# ---------------------------------------------------------------------------
# Test 1: New sidecar starts at SHADOW
# ---------------------------------------------------------------------------

def test_new_sidecar_starts_at_shadow(conn):
    _insert_audit(conn, "new_sidecar", 5)
    PromotionLadder().evaluate(conn)
    assert _get_stage(conn, "new_sidecar") == "SHADOW"


# ---------------------------------------------------------------------------
# Test 2: Promotes SHADOW → PAPER_SMALL after 50 signals with positive counterfactual
# ---------------------------------------------------------------------------

def test_promotes_after_50_signals(conn):
    # 50 shadow signals with positive edge → counterfactual PnL > 0
    _insert_audit(conn, "good_sidecar", 50, policy="SHADOW_ONLY", edge=0.08)
    PromotionLadder().evaluate(conn)
    assert _get_stage(conn, "good_sidecar") == "PAPER_SMALL"


def test_no_promote_below_50_signals(conn):
    _insert_audit(conn, "thin_sidecar", 49, policy="SHADOW_ONLY", edge=0.08)
    PromotionLadder().evaluate(conn)
    assert _get_stage(conn, "thin_sidecar") == "SHADOW"


# ---------------------------------------------------------------------------
# Test 3: Demotes on negative rolling PnL
# ---------------------------------------------------------------------------

def _insert_positions(conn, source, n, pnl_per_trade=-5.0):
    """Insert n closed positions for a given strategy_name."""
    for i in range(n):
        conn.execute(
            """INSERT INTO positions
               (strategy_name, market_id, ticker, city, target_date,
                side, size_usd, entry_price, status, realized_pnl,
                closed_at, opened_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                source, None, f"TICK{i}", "NYC", "2026-01-01",
                "YES", 20.0, 0.50, "LOST", pnl_per_trade,
                _now(), _now(), _now(),
            ),
        )
    conn.commit()


def test_demotes_on_negative_rolling_pnl(conn):
    # Put sidecar at PAPER_NORMAL stage
    conn.execute(
        "INSERT INTO sidecar_stages (name, stage, updated_at) VALUES (?,?,?)",
        ("bad_sidecar", "PAPER_NORMAL", _now()),
    )
    conn.commit()

    # Insert 20 losing trades
    _insert_positions(conn, "bad_sidecar", 20, pnl_per_trade=-5.0)
    # Insert some audit rows so the sidecar is known
    _insert_audit(conn, "bad_sidecar", 5, policy="PAPER_NORMAL")

    PromotionLadder().evaluate(conn)

    # Should demote from PAPER_NORMAL → PAPER_SMALL
    assert _get_stage(conn, "bad_sidecar") == "PAPER_SMALL"


# ---------------------------------------------------------------------------
# Test 4: SC4 — backtest positions must NOT trigger demotion
# ---------------------------------------------------------------------------

def _insert_positions_with_env(conn, source, n, pnl_per_trade, source_env):
    """Insert n closed positions with explicit source_env."""
    for i in range(n):
        conn.execute(
            """INSERT INTO positions
               (strategy_name, market_id, ticker, city, target_date,
                side, size_usd, entry_price, status, realized_pnl,
                source_env, closed_at, opened_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                source, None, f"TICK{i}", "NYC", "2026-01-01",
                "YES", 20.0, 0.50, "LOST", pnl_per_trade,
                source_env, _now(), _now(), _now(),
            ),
        )
    conn.commit()


def test_backtest_positions_excluded_from_rolling_pnl(conn):
    """SC4: backtest losses must not cause demotion of a sidecar with clean paper history."""
    conn.execute(
        "INSERT INTO sidecar_stages (name, stage, updated_at) VALUES (?,?,?)",
        ("rm_sidecar", "PAPER_NORMAL", _now()),
    )
    conn.commit()

    # 20 backtest losses — must be ignored
    _insert_positions_with_env(conn, "rm_sidecar", 20, pnl_per_trade=-5.0, source_env="backtest")
    # Only 5 real paper wins (insufficient for rolling PnL trigger — returns None → no demotion)
    _insert_positions_with_env(conn, "rm_sidecar", 5, pnl_per_trade=3.0, source_env="paper")
    _insert_audit(conn, "rm_sidecar", 5, policy="PAPER_NORMAL")

    PromotionLadder().evaluate(conn)

    # Backtest losses must be invisible — insufficient paper data → rolling_pnl=None → no demotion
    assert _get_stage(conn, "rm_sidecar") == "PAPER_NORMAL"


def test_backtest_positions_excluded_from_trade_pnl(conn):
    """SC4: backtest wins must not artificially promote a sidecar."""
    conn.execute(
        "INSERT INTO sidecar_stages (name, stage, updated_at) VALUES (?,?,?)",
        ("rm_sidecar2", "PAPER_SMALL", _now()),
    )
    conn.commit()

    # 35 backtest wins — must NOT count toward promotion threshold of 30
    _insert_positions_with_env(conn, "rm_sidecar2", 35, pnl_per_trade=5.0, source_env="backtest")
    # 0 real paper positions
    _insert_audit(conn, "rm_sidecar2", 10, policy="PAPER_SMALL")

    PromotionLadder().evaluate(conn)

    # Backtest wins excluded → trade_pnl=None (insufficient paper trades) → no promotion
    assert _get_stage(conn, "rm_sidecar2") == "PAPER_SMALL"
