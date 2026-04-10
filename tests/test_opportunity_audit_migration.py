"""
TASK-7: Test migration of zero-size PAPER_SMALL/PAPER_NORMAL rows.

BUG-3: Historical zero-size rows with policy_decision='PAPER_SMALL' or
'PAPER_NORMAL' and approved_size_usd<=0 were written before the
REJECT_ZERO_SIZE guard was added. They corrupt acceptance-rate metrics.

The migration renames them to REJECT_ZERO_SIZE.
"""
from __future__ import annotations

import pytest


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


def test_zero_size_paper_decisions_migrated_to_reject(conn):
    """
    Given opportunity_audit rows with PAPER_SMALL/PAPER_NORMAL and size<=0,
    after running the migration SQL they should all have policy_decision=REJECT_ZERO_SIZE.
    """
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()

    # Insert 5 zero-size PAPER_SMALL rows
    for i in range(5):
        conn.execute(
            """INSERT INTO opportunity_audit
               (cycle_number, timestamp, source, market_id, city, side,
                predicted_edge, confidence, epistemic_uncertainty,
                policy_decision, tier, approved_size_usd)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (i + 1, now, "test_sidecar", f"mkt-{i}", "NYC", "YES",
             0.10, 0.70, 0.05, "PAPER_SMALL", 1, 0.0),
        )

    # Insert 3 zero-size PAPER_NORMAL rows
    for i in range(3):
        conn.execute(
            """INSERT INTO opportunity_audit
               (cycle_number, timestamp, source, market_id, city, side,
                predicted_edge, confidence, epistemic_uncertainty,
                policy_decision, tier, approved_size_usd)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (i + 10, now, "test_sidecar", f"mkt-n{i}", "NYC", "YES",
             0.10, 0.70, 0.05, "PAPER_NORMAL", 1, 0.0),
        )

    # Insert 2 valid PAPER_SMALL rows with non-zero size (should NOT be migrated)
    for i in range(2):
        conn.execute(
            """INSERT INTO opportunity_audit
               (cycle_number, timestamp, source, market_id, city, side,
                predicted_edge, confidence, epistemic_uncertainty,
                policy_decision, tier, approved_size_usd)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (i + 20, now, "test_sidecar", f"mkt-v{i}", "NYC", "YES",
             0.10, 0.70, 0.05, "PAPER_SMALL", 1, 50.0),
        )

    conn.commit()

    # Run the migration SQL
    conn.execute("""
        UPDATE opportunity_audit
        SET policy_decision = 'REJECT_ZERO_SIZE'
        WHERE policy_decision IN ('PAPER_SMALL', 'PAPER_NORMAL')
          AND (approved_size_usd IS NULL OR approved_size_usd <= 0)
    """)
    conn.commit()

    # Verify: zero-size PAPER_SMALL/PAPER_NORMAL count should be 0
    zero_count = conn.execute(
        """SELECT COUNT(*) FROM opportunity_audit
           WHERE policy_decision IN ('PAPER_SMALL', 'PAPER_NORMAL')
             AND (approved_size_usd IS NULL OR approved_size_usd <= 0)"""
    ).fetchone()[0]
    assert zero_count == 0, f"Expected 0 zero-size paper rows after migration, got {zero_count}"

    # Verify: REJECT_ZERO_SIZE count should be 8 (5 + 3)
    reject_count = conn.execute(
        "SELECT COUNT(*) FROM opportunity_audit WHERE policy_decision='REJECT_ZERO_SIZE'"
    ).fetchone()[0]
    assert reject_count == 8, f"Expected 8 REJECT_ZERO_SIZE rows, got {reject_count}"

    # Verify: valid PAPER_SMALL rows with non-zero size remain intact
    valid_count = conn.execute(
        """SELECT COUNT(*) FROM opportunity_audit
           WHERE policy_decision='PAPER_SMALL' AND approved_size_usd > 0"""
    ).fetchone()[0]
    assert valid_count == 2, f"Expected 2 valid PAPER_SMALL rows, got {valid_count}"
