"""
Tests for experiments/eval_replay.py — Phase 4.

15 tests covering:
  - Stricter eval params produce fewer accepts
  - Firewall: no writes to positions or signal_log
  - Delta classification correctness
  - Overhead budget
  - Circuit breaker (disable / re-enable)
  - Architecture invariants (correct table, no wrong table, same conn)
  - Settlement integration (settle_frontier_decisions picks up eval rows)
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from experiments.eval_replay import (
    EVAL_VARIANT_ID,
    EVAL_REPLAY_DISABLE_CYCLES,
    run_eval_replay,
    is_replay_enabled,
    record_overrun,
    reset_overrun_counter,
)
from experiments.storage import init_experiment_db
from shared.params import Params
from strategies.base import Signal
from strategy_router.selector import select_signals as _real_select_signals
from tests.helpers.factories import make_db, make_settlement


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def reset_circuit_breaker():
    """Reset eval_replay module-level state before and after every test."""
    import experiments.eval_replay as er
    er._eval_replay_disabled_until_cycle = 0
    er._eval_replay_consecutive_overruns = 0
    yield
    er._eval_replay_disabled_until_cycle = 0
    er._eval_replay_consecutive_overruns = 0


@pytest.fixture()
def paper_conn(tmp_path):
    return make_db(tmp_path / "paper.db")


@pytest.fixture()
def exp_conn(tmp_path):
    return init_experiment_db(tmp_path / "exp.db")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sig(
    city: str = "NYC",
    ticker_prefix: str = "TEST",
    n: int = 1,
    price: float = 0.45,
    edge: float = 0.15,
    target_date: str = "2026-12-01",
    side: str = "YES",
    strategy: str = "value_entry",
) -> list[Signal]:
    return [
        Signal(
            strategy_name=strategy,
            market_id=f"{ticker_prefix}-{i:03d}",
            ticker=f"{ticker_prefix}-{i:03d}",
            source="polymarket",
            city=city,
            target_date=target_date,
            market_type="above",
            high_f=75.0,
            market_price=price,
            executable_price=price,
            executable_edge=edge,
            effective_prob=min(price + edge, 0.99),
            effective_price=price,
            is_shadow=False,
            side=side,
            confidence=0.7,
        )
        for i in range(n)
    ]


def _open_pos(city: str = "NYC", n: int = 1) -> list[dict[str, Any]]:
    return [
        {
            "city": city,
            "size_usd": 50.0,
            "side": "YES",
            "market_type": "above",
            "status": "OPENED",
            "strategy_name": "value_entry",
            "ticker": f"OPEN-{city}-{i}",
            "target_date": "2026-11-15",
        }
        for i in range(n)
    ]


def _run(paper_conn, exp_conn, signals, open_positions=None, explore_orders=None,
         eval_overrides=None, explore_params=None, bankroll=1000.0, cycle=1):
    """Thin wrapper around run_eval_replay with sensible defaults."""
    if open_positions is None:
        open_positions = []
    if explore_orders is None:
        # Default: mark all signals as explore-accepted
        explore_orders = [
            {"signal": s, "size_usd": 50.0, "reason_skipped": None}
            for s in signals
        ]
    if eval_overrides is None:
        eval_overrides = {}
    if explore_params is None:
        explore_params = Params()

    return run_eval_replay(
        paper_conn=paper_conn,
        experiment_conn=exp_conn,
        cycle_number=cycle,
        snapshot_id=None,
        run_id=None,
        explore_orders=explore_orders,
        all_signals=signals,
        allocations={"value_entry": 500.0},
        open_positions=open_positions,
        bankroll=bankroll,
        explore_params=explore_params,
        eval_overrides=eval_overrides,
        component_health=None,
        degradation_multiplier=1.0,
    )


# ---------------------------------------------------------------------------
# Test 1: stricter eval params produce fewer accepts than paper params
# ---------------------------------------------------------------------------

def test_run_eval_replay_with_stricter_params_produces_fewer_accepts(paper_conn, exp_conn):
    """Eval profile's max_positions_per_city=3 blocks signals when 3 positions already open."""
    # 3 open NYC positions — paper (limit=5) could accept more, eval (limit=3) cannot
    open_pos = _open_pos("NYC", n=3)
    signals = _sig("NYC", n=2)
    explore_params = Params(max_positions_per_city=5)
    eval_overrides = {"max_positions_per_city": 3}

    # Explore: with paper params (limit=5), both signals can proceed
    explore_orders = [o for o in _real_select_signals(
        signals, {"value_entry": 500.0}, open_pos, 1000.0, explore_params,
        paper_mode=True, conn=paper_conn,
    )]

    result = _run(paper_conn, exp_conn, signals, open_pos, explore_orders,
                  eval_overrides, explore_params)
    assert not result["skipped"]

    rows = exp_conn.execute(
        "SELECT decision, reason FROM experiment_decisions WHERE variant_id=?",
        (EVAL_VARIANT_ID,),
    ).fetchall()
    assert len(rows) > 0
    eval_accepts = sum(1 for r in rows if r["decision"] == "ACCEPT")
    explore_accepts = sum(1 for o in explore_orders if o.get("reason_skipped") is None)
    assert eval_accepts < explore_accepts, (
        f"Expected eval accepts ({eval_accepts}) < explore accepts ({explore_accepts})"
    )


# ---------------------------------------------------------------------------
# Test 2: does not write to positions table
# ---------------------------------------------------------------------------

def test_run_eval_replay_does_not_write_to_positions_table(paper_conn, exp_conn):
    signals = _sig(n=2)
    count_before = paper_conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    _run(paper_conn, exp_conn, signals)
    count_after = paper_conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    assert count_after == count_before


# ---------------------------------------------------------------------------
# Test 3: does not write to signal_log table
# ---------------------------------------------------------------------------

def test_run_eval_replay_does_not_write_to_signal_log_table(paper_conn, exp_conn):
    signals = _sig(n=2)
    count_before = paper_conn.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
    _run(paper_conn, exp_conn, signals)
    count_after = paper_conn.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
    assert count_after == count_before


# ---------------------------------------------------------------------------
# Test 4: records all four delta classification values
# ---------------------------------------------------------------------------

def test_run_eval_replay_records_delta_classification(paper_conn, exp_conn):
    """explore_only_accept: eval rejects (city_limit) but explore accepted."""
    open_pos = _open_pos("NYC", n=3)
    signals = _sig("NYC", n=1)

    # Explore accepted the signal (paper has higher limit)
    explore_orders = [{"signal": signals[0], "size_usd": 50.0, "reason_skipped": None}]
    eval_overrides = {"max_positions_per_city": 3}   # eval blocked at limit=3

    _run(paper_conn, exp_conn, signals, open_pos, explore_orders, eval_overrides)

    row = exp_conn.execute(
        "SELECT delta_vs_official FROM experiment_decisions WHERE variant_id=?",
        (EVAL_VARIANT_ID,),
    ).fetchone()
    assert row is not None
    assert row["delta_vs_official"] == "explore_only_accept"


# ---------------------------------------------------------------------------
# Test 5: overhead under 500ms for typical signal count
# ---------------------------------------------------------------------------

def test_run_eval_replay_overhead_under_500ms_for_typical_signal_count(paper_conn, exp_conn):
    signals = _sig(n=50)
    result = _run(paper_conn, exp_conn, signals)
    assert not result["skipped"]
    assert result["elapsed_ms"] < 500.0, (
        f"eval_replay took {result['elapsed_ms']:.0f}ms (budget: 500ms)"
    )


# ---------------------------------------------------------------------------
# Test 6: circuit breaker disables after 3 consecutive overruns
# ---------------------------------------------------------------------------

def test_circuit_breaker_disables_after_3_overruns():
    import experiments.eval_replay as er
    assert er._eval_replay_disabled_until_cycle == 0

    record_overrun(cycle_number=10)
    record_overrun(cycle_number=10)
    assert er._eval_replay_disabled_until_cycle == 0  # not yet

    record_overrun(cycle_number=10)  # 3rd overrun triggers disable
    expected_cycle = 10 + EVAL_REPLAY_DISABLE_CYCLES
    assert er._eval_replay_disabled_until_cycle == expected_cycle
    assert er._eval_replay_consecutive_overruns == 0  # reset after disable


# ---------------------------------------------------------------------------
# Test 7: circuit breaker re-enables after cooldown
# ---------------------------------------------------------------------------

def test_circuit_breaker_re_enables_after_cooldown():
    import experiments.eval_replay as er
    er._eval_replay_disabled_until_cycle = 20

    assert not is_replay_enabled(19)   # still in cooldown
    assert is_replay_enabled(20)        # cooldown expired — re-enabled
    assert is_replay_enabled(21)        # still enabled

    # When disabled_until is reset to 0, any cycle number is enabled
    er._eval_replay_disabled_until_cycle = 0
    assert is_replay_enabled(0)
    assert is_replay_enabled(1)


# ---------------------------------------------------------------------------
# Test 8: eval replay skipped when circuit breaker is active
# ---------------------------------------------------------------------------

def test_eval_replay_skipped_when_disabled(paper_conn, exp_conn):
    import experiments.eval_replay as er
    er._eval_replay_disabled_until_cycle = 999  # disabled until far future

    result = _run(paper_conn, exp_conn, _sig(), cycle=1)
    assert result["skipped"] is True
    assert result["reason"] == "circuit_breaker"

    # No rows written
    count = exp_conn.execute(
        "SELECT COUNT(*) FROM experiment_decisions WHERE variant_id=?",
        (EVAL_VARIANT_ID,),
    ).fetchone()[0]
    assert count == 0


# ---------------------------------------------------------------------------
# Test 9: writes to experiment_decisions with variant_id='paper_eval'
# ---------------------------------------------------------------------------

def test_eval_replay_writes_to_experiment_decisions_with_variant_id_paper_eval(paper_conn, exp_conn):
    signals = _sig(n=2)
    result = _run(paper_conn, exp_conn, signals)
    assert not result["skipped"]

    rows = exp_conn.execute(
        "SELECT variant_id FROM experiment_decisions WHERE variant_id=?",
        (EVAL_VARIANT_ID,),
    ).fetchall()
    assert len(rows) > 0
    assert all(r["variant_id"] == "paper_eval" for r in rows)


# ---------------------------------------------------------------------------
# Test 10: does NOT create a paper_eval_decisions table (old wrong design)
# ---------------------------------------------------------------------------

def test_eval_replay_does_NOT_create_paper_eval_decisions_table(paper_conn, exp_conn):
    """Regression: eval rows must go to experiment_decisions, not a separate table."""
    signals = _sig(n=2)
    _run(paper_conn, exp_conn, signals)

    # Check paper_conn
    paper_tables = {
        r[0]
        for r in paper_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "paper_eval_decisions" not in paper_tables, (
        "paper_eval_decisions table was created in paper_bot.db — this is the old wrong design"
    )

    # Check exp_conn
    exp_tables = {
        r[0]
        for r in exp_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "paper_eval_decisions" not in exp_tables, (
        "paper_eval_decisions table was created in experiment_platform.db"
    )


# ---------------------------------------------------------------------------
# Test 11: passes same paper_conn to select_signals
# ---------------------------------------------------------------------------

def test_eval_replay_passes_same_paper_conn_to_select_signals(paper_conn, exp_conn):
    """select_signals must receive the same conn object as paper_conn."""
    captured: list[Any] = []

    def _capturing_select(signals, allocations, positions, bankroll, params, **kwargs):
        captured.append(kwargs.get("conn"))
        return _real_select_signals(signals, allocations, positions, bankroll, params, **kwargs)

    with patch("strategy_router.selector.select_signals", _capturing_select):
        _run(paper_conn, exp_conn, _sig())

    assert len(captured) == 1, "select_signals should be called exactly once by eval_replay"
    assert captured[0] is paper_conn, (
        "eval_replay must pass paper_conn to select_signals (not None or a different conn)"
    )


# ---------------------------------------------------------------------------
# Test 12: select_signals is verified read-only (static analysis)
# ---------------------------------------------------------------------------

def test_eval_replay_select_signals_call_is_verified_read_only():
    """Regression: selector.py must contain no SQL write statements.

    Strips Python comment lines first so comment text like '# Update tracking'
    does not produce a false positive. Only string literals and code matter.
    If this test fails, eval-replay would mutate paper state when passing paper_conn.
    """
    selector_path = Path(__file__).parent.parent / "strategy_router" / "selector.py"
    src = selector_path.read_text()
    # Remove comment lines before scanning so "# Update tracking" doesn't trigger
    non_comment_lines = [
        line for line in src.splitlines()
        if not line.strip().startswith("#")
    ]
    src_no_comments = "\n".join(non_comment_lines)
    write_matches = re.findall(
        r"\b(INSERT|UPDATE|DELETE|REPLACE)\b", src_no_comments, re.IGNORECASE
    )
    assert not write_matches, (
        f"strategy_router/selector.py contains write SQL — eval-replay safety violation: "
        f"{write_matches}"
    )


# ---------------------------------------------------------------------------
# Test 13: eval rows are picked up by settle_frontier_decisions
# ---------------------------------------------------------------------------

def test_eval_rows_are_picked_up_by_settle_frontier_decisions(paper_conn, exp_conn):
    """Integration: settle_frontier_decisions processes eval rows with classification=NULL."""
    from experiments.frontier import settle_frontier_decisions

    signals = _sig(city="NYC", target_date="2026-12-01")
    result = _run(paper_conn, exp_conn, signals)
    assert result["rows_written"] > 0

    # All rows start unsettled
    unsettled_before = exp_conn.execute(
        "SELECT COUNT(*) FROM experiment_decisions "
        "WHERE variant_id=? AND classification IS NULL",
        (EVAL_VARIANT_ID,),
    ).fetchone()[0]
    assert unsettled_before > 0

    # Add settlement so settle_frontier_decisions can classify the rows
    make_settlement(paper_conn, city="NYC", target_date="2026-12-01", actual_high_f=76.0)

    settled_count = settle_frontier_decisions(exp_conn, paper_conn)
    assert settled_count > 0


# ---------------------------------------------------------------------------
# Test 14: eval decisions get classification after settlement pass
# ---------------------------------------------------------------------------

def test_eval_decisions_get_classification_after_settlement_pass(paper_conn, exp_conn):
    """Integration: after settlement, rows have a non-NULL classification."""
    from experiments.frontier import settle_frontier_decisions

    # Signal for a market above 75°F — actual=76°F means YES wins
    signals = _sig(city="NYC", target_date="2026-12-01", side="YES")
    explore_orders = [{"signal": signals[0], "size_usd": 50.0, "reason_skipped": None}]
    _run(paper_conn, exp_conn, signals, explore_orders=explore_orders)

    make_settlement(paper_conn, city="NYC", target_date="2026-12-01", actual_high_f=76.0)
    settle_frontier_decisions(exp_conn, paper_conn)

    rows = exp_conn.execute(
        "SELECT classification FROM experiment_decisions WHERE variant_id=?",
        (EVAL_VARIANT_ID,),
    ).fetchall()
    classified = [r["classification"] for r in rows if r["classification"] is not None]
    assert len(classified) > 0, "Expected at least one classified row after settlement"
    valid = {"TRUE_ACCEPT", "FALSE_ACCEPT", "TRUE_REJECT", "FALSE_REJECT"}
    for cls in classified:
        assert cls in valid, f"Unexpected classification value: {cls}"


# ---------------------------------------------------------------------------
# Test 15: circuit breaker re-enable writes audit row to paper_conn
# ---------------------------------------------------------------------------

def test_eval_replay_circuit_breaker_audit_on_reenable(paper_conn, exp_conn):
    """When circuit breaker transitions from disabled → enabled, audit row is written."""
    from state.audit import init_audit_table
    import experiments.eval_replay as er

    init_audit_table(paper_conn)

    # Set circuit breaker to expire at cycle 5, call at cycle 5 (re-enable transition)
    er._eval_replay_disabled_until_cycle = 5

    _run(paper_conn, exp_conn, _sig(), cycle=5)

    # Audit row should have been written for re-enable event
    row = paper_conn.execute(
        "SELECT action FROM system_audit_log WHERE action='circuit_breaker_re_enabled' LIMIT 1"
    ).fetchone()
    assert row is not None, "Expected audit row for circuit_breaker_re_enabled"
    assert er._eval_replay_disabled_until_cycle == 0  # reset after re-enable
