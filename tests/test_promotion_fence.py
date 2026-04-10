"""
TASK-6: Tests for sidecar promotion fence (quarantine_start_at column).

BUG-2: PromotionLadder evaluated wins/losses from all history, including
pre-quarantine 'bad' rows that caused bad decisions to be recorded.
The fix adds quarantine_start_at to sidecar_stages and filters out
positions/counterfactuals opened before that timestamp.
"""
from __future__ import annotations

import pytest
from datetime import datetime, timezone, timedelta


# ---------------------------------------------------------------------------
# Fixture: in-memory DB initialized via init_db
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


# ---------------------------------------------------------------------------
# Step 6a: Schema — quarantine_start_at column must exist
# ---------------------------------------------------------------------------

def test_sidecar_stages_has_quarantine_start_at_column(conn):
    """sidecar_stages table must have a quarantine_start_at TEXT column."""
    info = conn.execute("PRAGMA table_info(sidecar_stages)").fetchall()
    col_names = [row[1] for row in info]
    assert "quarantine_start_at" in col_names, (
        f"Column quarantine_start_at missing from sidecar_stages. Columns: {col_names}"
    )


# ---------------------------------------------------------------------------
# Step 6c: PromotionLadder respects the fence
# ---------------------------------------------------------------------------

def _days_ago(n: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=n)).isoformat()


def _insert_positions(conn, city: str, strategy: str, status: str, count: int,
                      opened_at: str, source_env: str = "paper"):
    """Insert count positions with given status, city, strategy, opened_at."""
    from tests.helpers.factories import make_position
    for _ in range(count):
        make_position(
            conn, city=city, status=status, strategy_name=strategy,
            source_env=source_env, opened_at=opened_at,
        )


def _get_stage(conn, name: str) -> str | None:
    row = conn.execute(
        "SELECT stage FROM sidecar_stages WHERE name=?", (name,)
    ).fetchone()
    return row[0] if row else None


def test_promotion_excludes_pre_fence_positions(conn):
    """A sidecar with 30+ pre-fence WON positions (all before quarantine_start_at)
    and none after must NOT be promoted from PAPER_SMALL.
    """
    from opportunity.promotion import PromotionLadder

    sidecar_name = "test_sidecar_a"
    fence_date = _days_ago(7)   # fence = 7 days ago
    old_date = _days_ago(30)    # positions opened 30 days ago (before fence)

    # Insert sidecar at PAPER_SMALL stage with quarantine fence
    conn.execute(
        "INSERT OR IGNORE INTO sidecar_stages (name, stage, quarantine_start_at, updated_at) "
        "VALUES (?,?,?,datetime('now'))",
        (sidecar_name, "PAPER_SMALL", fence_date),
    )
    conn.commit()

    # Insert 35 WON positions — all opened BEFORE the fence
    _insert_positions(conn, "NYC", sidecar_name, "WON", 35, old_date)

    # Also write 50+ opportunity_audit rows (so signal count check passes)
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    for _ in range(55):
        conn.execute(
            """INSERT INTO opportunity_audit
               (cycle_number, timestamp, source, market_id, city, side,
                predicted_edge, confidence, epistemic_uncertainty,
                policy_decision, tier, approved_size_usd)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (1, now, sidecar_name, "mkt-test", "NYC", "YES",
             0.10, 0.70, 0.05, "SHADOW_ONLY", 1, 0.0),
        )
    conn.commit()

    PromotionLadder().evaluate(conn)

    stage_after = _get_stage(conn, sidecar_name)
    # Should NOT promote from PAPER_SMALL to PAPER_NORMAL — all wins are pre-fence
    assert stage_after == "PAPER_SMALL", (
        f"Expected sidecar to stay at PAPER_SMALL with only pre-fence wins, got: {stage_after}"
    )


def test_promotion_includes_post_fence_positions(conn):
    """A sidecar with 30+ post-fence WON positions (after quarantine_start_at)
    SHOULD be promoted from PAPER_SMALL to PAPER_NORMAL.
    """
    from opportunity.promotion import PromotionLadder

    sidecar_name = "test_sidecar_b"
    fence_date = _days_ago(60)  # fence = 60 days ago
    recent_date = _days_ago(30)  # positions opened 30 days ago (after fence)

    # Insert sidecar at PAPER_SMALL stage with quarantine fence set to 60 days ago
    conn.execute(
        "INSERT OR IGNORE INTO sidecar_stages (name, stage, quarantine_start_at, updated_at) "
        "VALUES (?,?,?,datetime('now'))",
        (sidecar_name, "PAPER_SMALL", fence_date),
    )
    conn.commit()

    # Insert 32 WON and 3 LOST positions — all opened AFTER the fence
    _insert_positions(conn, "NYC", sidecar_name, "WON", 32, recent_date)
    _insert_positions(conn, "NYC", sidecar_name, "LOST", 3, recent_date)

    # Insert opportunity_audit rows so _evaluate_all picks up this sidecar
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    for _ in range(5):
        conn.execute(
            """INSERT INTO opportunity_audit
               (cycle_number, timestamp, source, market_id, city, side,
                predicted_edge, confidence, epistemic_uncertainty,
                policy_decision, tier, approved_size_usd)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (1, now, sidecar_name, "mkt-test", "NYC", "YES",
             0.10, 0.70, 0.05, "PAPER_SMALL", 1, 50.0),
        )
    conn.commit()

    PromotionLadder().evaluate(conn)

    stage_after = _get_stage(conn, sidecar_name)
    # Should promote from PAPER_SMALL → PAPER_NORMAL: 32 wins, net PnL > 0
    assert stage_after == "PAPER_NORMAL", (
        f"Expected PAPER_NORMAL with 32 post-fence wins, got: {stage_after}"
    )
