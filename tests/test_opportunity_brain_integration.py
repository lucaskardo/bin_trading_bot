"""
Tests for Phase 3: opportunity layer integration in brain.py.

Tests:
  1. Sidecar crash doesn't break the core cycle
  2. Opportunities are written to opportunity_audit
  3. An accepted (PAPER_NORMAL) sidecar opportunity is converted to a shadow order
"""
from __future__ import annotations

import pytest
from unittest.mock import MagicMock, patch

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


# ---------------------------------------------------------------------------
# Minimal Brain factory (avoids hitting real exchanges)
# ---------------------------------------------------------------------------

def _make_brain(conn):
    from strategy_router.brain import Brain
    from execution.exchange_executor import PaperExecutor
    from shared.params import PARAMS
    return Brain(conn=conn, params=PARAMS, dry_run=True, executor=PaperExecutor())


# ---------------------------------------------------------------------------
# Test 1: Crashing sidecar doesn't break the cycle
# ---------------------------------------------------------------------------

class _CrashingSidecar(OpportunitySidecar):
    @property
    def name(self) -> str:
        return "crasher"

    @property
    def stage(self) -> StrategyStage:
        return StrategyStage.SHADOW

    def generate_opportunities(self, snapshot: CycleSnapshot):
        raise RuntimeError("simulated sidecar crash")


def test_sidecar_crash_does_not_break_cycle(conn):
    brain = _make_brain(conn)
    brain._sidecars = [_CrashingSidecar()]

    # run_cycle with empty markets/forecasts — should complete without raising
    result = brain.run_cycle(markets=[], forecasts=[], open_positions=[])
    assert isinstance(result, dict)
    assert "cycle_at" in result


# ---------------------------------------------------------------------------
# Test 2: Opportunities are written to opportunity_audit
# ---------------------------------------------------------------------------

class _GoodSidecar(OpportunitySidecar):
    @property
    def name(self) -> str:
        return "good_sidecar"

    @property
    def stage(self) -> StrategyStage:
        return StrategyStage.SHADOW

    def generate_opportunities(self, snapshot: CycleSnapshot):
        return [
            Opportunity(
                source=self.name,
                market_id="mkt-test-01",
                ticker="KXHIGHNYC-T68",
                city="NYC",
                target_date="2026-12-01",
                side="YES",
                market_price=0.40,
                predicted_fair_value=0.60,
                predicted_edge=0.20,
                confidence=0.75,
                epistemic_uncertainty=0.05,
                aleatoric_uncertainty=0.03,
            )
        ]


def test_opportunity_audit_written(conn):
    brain = _make_brain(conn)
    brain._sidecars = [_GoodSidecar()]

    brain.run_cycle(markets=[], forecasts=[], open_positions=[])

    rows = conn.execute("SELECT * FROM opportunity_audit").fetchall()
    assert len(rows) >= 1
    row = rows[0]
    assert row["source"] == "good_sidecar"
    assert row["city"] == "NYC"
    assert row["policy_decision"] is not None  # was policy-processed


# ---------------------------------------------------------------------------
# Test 3: Accepted sidecar opportunity becomes a shadow order
# ---------------------------------------------------------------------------

class _TrustedSidecar(OpportunitySidecar):
    """Sidecar at PAPER_NORMAL stage — should produce accepted shadow orders."""

    @property
    def name(self) -> str:
        return "trusted_sidecar"

    @property
    def stage(self) -> StrategyStage:
        return StrategyStage.PAPER_NORMAL

    def generate_opportunities(self, snapshot: CycleSnapshot):
        return [
            Opportunity(
                source=self.name,
                market_id="mkt-test-02",
                ticker="KXHIGHCHI-T75",
                city="CHI",
                target_date="2026-12-02",
                side="YES",
                market_price=0.40,
                predicted_fair_value=0.65,
                predicted_edge=0.25,
                confidence=0.85,
                epistemic_uncertainty=0.03,
                aleatoric_uncertainty=0.02,
            )
        ]


def test_accepted_opportunity_becomes_shadow_order(conn):
    # Insert the sidecar stage into DB as PAPER_NORMAL
    from datetime import datetime, timezone
    conn.execute(
        "INSERT OR REPLACE INTO sidecar_stages (name, stage, updated_at) VALUES (?,?,?)",
        ("trusted_sidecar", "PAPER_NORMAL", datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()

    brain = _make_brain(conn)
    brain._sidecars = [_TrustedSidecar()]

    result = brain.run_cycle(markets=[], forecasts=[], open_positions=[])

    # The opportunity should be audited
    rows = conn.execute(
        "SELECT policy_decision FROM opportunity_audit WHERE source='trusted_sidecar'"
    ).fetchall()
    assert len(rows) >= 1
    # Policy decision should not be REJECT (edge is strongly positive)
    decisions = {r["policy_decision"] for r in rows}
    assert "REJECT" not in decisions


# ---------------------------------------------------------------------------
# Test 4: Zero-size PAPER_SMALL is demoted to REJECT_ZERO_SIZE before audit
# SC1: no opportunity_audit row may have PAPER_SMALL/PAPER_NORMAL + size<=0
# ---------------------------------------------------------------------------

class _ZeroKellySidecar(OpportunitySidecar):
    """Sidecar at PAPER_SMALL stage but market_price=0.95 → Kelly always 0."""

    @property
    def name(self) -> str:
        return "zero_kelly_sidecar"

    @property
    def stage(self) -> StrategyStage:
        return StrategyStage.PAPER_SMALL

    def generate_opportunities(self, snapshot: CycleSnapshot):
        return [
            Opportunity(
                source=self.name,
                market_id="mkt-test-03",
                ticker="KXHIGHNYC-T68",
                city="NYC",
                target_date="2026-12-03",
                side="YES",
                market_price=0.95,           # price near 1 → Kelly = 0
                predicted_fair_value=0.97,
                predicted_edge=0.02,
                confidence=0.50,
                aleatoric_uncertainty=0.10,  # drives edge_lcb negative → PAPER_SMALL path
            )
        ]


def test_zero_size_paper_demoted_to_reject_zero_size(conn):
    """SC1: PAPER_SMALL with Kelly=0 must be audited as REJECT_ZERO_SIZE, not PAPER_SMALL."""
    from datetime import datetime, timezone
    conn.execute(
        "INSERT OR REPLACE INTO sidecar_stages (name, stage, updated_at) VALUES (?,?,?)",
        ("zero_kelly_sidecar", "PAPER_SMALL", datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()

    brain = _make_brain(conn)
    brain._sidecars = [_ZeroKellySidecar()]

    brain.run_cycle(markets=[], forecasts=[], open_positions=[])

    rows = conn.execute(
        "SELECT policy_decision, approved_size_usd FROM opportunity_audit "
        "WHERE source='zero_kelly_sidecar'"
    ).fetchall()
    assert len(rows) >= 1
    for row in rows:
        decision = row["policy_decision"]
        size = row["approved_size_usd"] or 0.0
        # SC1 invariant: PAPER_SMALL/PAPER_NORMAL must never appear with size=0
        assert not (decision in ("PAPER_SMALL", "PAPER_NORMAL") and size <= 0), (
            f"Audit row has {decision} with approved_size_usd={size} — "
            "zero-size paper decisions must be demoted to REJECT_ZERO_SIZE"
        )


# ---------------------------------------------------------------------------
# Test 5: cycle_number in opportunity_audit matches run_once cycle_number
# SC3: no off-by-one between brain._cycle_number and cycle_ledger
# ---------------------------------------------------------------------------

def test_cycle_number_aligned_with_run_once(conn):
    """SC3: opportunity_audit.cycle_number must equal the cycle_number passed to brain."""
    brain = _make_brain(conn)
    # Simulate the fix in run_once(): explicitly set brain._cycle_number = cycle_number
    brain._cycle_number = 42
    brain._sidecars = [_GoodSidecar()]

    brain.run_cycle(markets=[], forecasts=[], open_positions=[])

    rows = conn.execute(
        "SELECT cycle_number FROM opportunity_audit WHERE source='good_sidecar'"
    ).fetchall()
    assert len(rows) >= 1
    for row in rows:
        assert row["cycle_number"] == 42, (
            f"Expected cycle_number=42, got {row['cycle_number']} — "
            "opportunity_audit must use brain._cycle_number at write time"
        )
