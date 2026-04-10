"""
TASK-4: Sidecar lineage atomicity test.

Verifies that if _write_signal_log raises during the sidecar path,
the opportunity_audit rows for that cycle are also rolled back
(SAVEPOINT atomicity).
"""
from __future__ import annotations

import pytest
from unittest.mock import patch

from opportunity.types import (
    Opportunity, StrategyStage, CycleSnapshot, OpportunitySidecar,
)


# ---------------------------------------------------------------------------
# Fixture: in-memory DB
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


def _make_brain(conn):
    from strategy_router.brain import Brain
    from execution.exchange_executor import PaperExecutor
    from shared.params import PARAMS
    return Brain(conn=conn, params=PARAMS, dry_run=True, executor=PaperExecutor())


# ---------------------------------------------------------------------------
# A sidecar that generates one high-edge opportunity (should produce non-zero size)
# ---------------------------------------------------------------------------

class _StableSidecar(OpportunitySidecar):
    @property
    def name(self) -> str:
        return "stable_sidecar"

    @property
    def stage(self) -> StrategyStage:
        return StrategyStage.PAPER_NORMAL

    def generate_opportunities(self, snapshot: CycleSnapshot):
        return [
            Opportunity(
                source=self.name,
                market_id="mkt-lineage-01",
                ticker="KXHIGHNYC-T68",
                city="NYC",
                target_date="2026-12-01",
                side="YES",
                market_price=0.25,
                predicted_fair_value=0.65,
                predicted_edge=0.40,
                confidence=0.95,
                epistemic_uncertainty=0.02,
                aleatoric_uncertainty=0.01,
            )
        ]


def test_signal_log_failure_rolls_back_opportunity_audit(conn):
    """When _write_signal_log raises during sidecar path, opportunity_audit rows
    for that cycle must be rolled back (SAVEPOINT atomicity).
    """
    from tests.helpers.factories import make_position

    brain = _make_brain(conn)
    brain._sidecars = [_StableSidecar()]

    # Insert sidecar stage so it gets PAPER_NORMAL treatment
    conn.execute(
        "INSERT OR IGNORE INTO sidecar_stages (name, stage) VALUES (?,?)",
        ("stable_sidecar", "PAPER_NORMAL"),
    )

    # Insert enough wins for city "NYC" so Kelly sizing yields > 0
    for i in range(12):
        make_position(conn, city="NYC", status="WON", strategy_name="stable_sidecar",
                      source_env="paper")
    for i in range(2):
        make_position(conn, city="NYC", status="LOST", strategy_name="stable_sidecar",
                      source_env="paper")
    conn.commit()

    # Capture cycle_number used during the run (before increment at end)
    initial_cycle = brain._cycle_number

    # Patch _write_signal_log on sidecar path to raise
    def _raising_write(conn_arg, cycle_number, orders):
        raise RuntimeError("simulated signal_log failure")

    brain._write_signal_log = _raising_write

    # Run cycle — should not raise (opportunity layer catches and continues)
    result = brain.run_cycle(markets=[], forecasts=[], open_positions=[])
    assert isinstance(result, dict)

    # After SAVEPOINT rollback, there should be 0 opportunity_audit rows for this cycle
    rows = conn.execute(
        "SELECT COUNT(*) FROM opportunity_audit WHERE cycle_number=?",
        (initial_cycle,),
    ).fetchone()[0]
    assert rows == 0, (
        f"Expected 0 opportunity_audit rows after signal_log failure "
        f"(cycle {initial_cycle}), got {rows}"
    )
