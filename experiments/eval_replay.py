"""
Eval-replay: runs select_signals a second time per cycle with eval-mode params,
records what the decisions would have been without executing them.

This is Option 3 from the dual-paper-profile discussion: single process, single
DB, single dashboard, but two parallel decision streams tagged by variant_id.

Eval rows go into the EXISTING experiment_platform.db.experiment_decisions table
(experiments/storage.py:89-122) with variant_id='paper_eval'. The existing
settle_frontier_decisions() worker (experiments/frontier.py:66) picks them up
automatically — no new table, no new pipeline.

Performance budget: 200ms warning, 500ms self-disable for 10 cycles.
"""
from __future__ import annotations

import sys
import time
from dataclasses import replace as dc_replace
from datetime import datetime, timezone
from typing import Any, Optional

from shared.params import Params

# Performance budget
EVAL_REPLAY_WARN_MS = 200.0
EVAL_REPLAY_DISABLE_MS = 500.0
EVAL_REPLAY_DISABLE_CYCLES = 10

# Variant tag written to experiment_decisions.variant_id for all eval-replay rows
EVAL_VARIANT_ID = "paper_eval"

# Module-level circuit breaker state (mirrors experiments/health.py pattern)
_eval_replay_disabled_until_cycle: int = 0
_eval_replay_consecutive_overruns: int = 0

# NO new table. Eval-replay writes into experiment_decisions with variant_id='paper_eval'.
# If you see "CREATE TABLE paper_eval_decisions" anywhere, that is the old wrong design.


def is_replay_enabled(cycle_number: int) -> bool:
    """Return True if eval-replay should run this cycle."""
    global _eval_replay_disabled_until_cycle
    if cycle_number < _eval_replay_disabled_until_cycle:
        return False
    return True


def record_overrun(cycle_number: int) -> None:
    """Increment overrun counter; disable eval-replay for EVAL_REPLAY_DISABLE_CYCLES if threshold hit."""
    global _eval_replay_consecutive_overruns, _eval_replay_disabled_until_cycle
    _eval_replay_consecutive_overruns += 1
    if _eval_replay_consecutive_overruns >= 3:
        _eval_replay_disabled_until_cycle = cycle_number + EVAL_REPLAY_DISABLE_CYCLES
        _eval_replay_consecutive_overruns = 0
        print(
            f"[eval_replay] DISABLED for {EVAL_REPLAY_DISABLE_CYCLES} cycles "
            f"after 3 consecutive overruns. Re-enable at cycle "
            f"{_eval_replay_disabled_until_cycle}",
            file=sys.stderr,
        )


def reset_overrun_counter() -> None:
    """Reset consecutive overrun counter after a cycle within budget."""
    global _eval_replay_consecutive_overruns
    _eval_replay_consecutive_overruns = 0


def run_eval_replay(
    paper_conn: Any,                      # paper_bot.db — passed to select_signals for cooldown/Kelly reads
    experiment_conn: Any,                 # experiment_platform.db — where eval rows are written
    cycle_number: int,
    snapshot_id: Optional[str],
    run_id: Optional[str],
    explore_orders: list[dict],
    all_signals: list,
    allocations: dict,
    open_positions: list[dict],
    bankroll: float,
    explore_params: Params,
    eval_overrides: dict,
    component_health: Optional[dict],
    degradation_multiplier: float,
) -> dict:
    """
    Run select_signals a second time with eval-mode params and record would-be
    decisions in experiment_platform.db.experiment_decisions (variant_id='paper_eval').
    Returns a timing dict.

    CRITICAL: select_signals is verified read-only when conn is provided (only SELECT
    queries at lines 116, 359, 428 of strategy_router/selector.py — verified in
    Phase 4 Gate 2). The same paper_conn as the explore call is passed to maintain
    identical cooldown state, city win/loss history, and strategy-registry gating.
    Using conn=None would silently disable those gates, corrupting every Phase 5+ metric.

    Never executes anything. Never writes to positions or signal_log in paper_bot.db.
    Only writes to experiment_platform.db.experiment_decisions.
    """
    global _eval_replay_disabled_until_cycle

    # Detect circuit breaker re-enable transition and write audit row exactly once.
    # After resetting, is_replay_enabled() will see disabled_until=0 and return True.
    if 0 < _eval_replay_disabled_until_cycle <= cycle_number:
        try:
            from state.audit import write_audit_event
            write_audit_event(
                paper_conn,
                actor="system:eval_replay",
                action="circuit_breaker_re_enabled",
                reason=f"cooldown expired at cycle {cycle_number}",
            )
        except Exception:
            pass
        _eval_replay_disabled_until_cycle = 0

    if not is_replay_enabled(cycle_number):
        return {"skipped": True, "reason": "circuit_breaker"}

    t0 = time.monotonic()

    # Ensure experiment tables exist — idempotent; capture hook usually does this first,
    # but defensively re-run in case the capture hook was skipped this cycle.
    try:
        from experiments.storage import _EXPERIMENT_TABLES_SQL
        experiment_conn.executescript(_EXPERIMENT_TABLES_SQL)
    except Exception:
        pass  # tables already exist, or a transient error — proceed

    # Build eval params: start from explore_params (which has paper overrides applied)
    # and override with eval values (mostly live defaults, stripping paper relaxations).
    eval_params = dc_replace(explore_params, **eval_overrides)

    # Re-run select_signals with eval params.
    # SAME paper_conn as explore call: identical cooldown gating, city win/loss history,
    # and strategy-registry state. This is intentional — both calls evaluate the SAME
    # world snapshot so the delta comparison is meaningful.
    from strategy_router.selector import select_signals
    eval_orders = select_signals(
        all_signals,
        allocations,
        open_positions,
        bankroll,
        eval_params,
        paper_mode=True,
        component_health=component_health if component_health else None,
        degradation_multiplier=degradation_multiplier,
        conn=paper_conn,
    )

    # Build explore decision lookup by (ticker|strategy|side) for delta classification.
    explore_lookup: dict[str, dict] = {}
    for o in explore_orders:
        sig = o.get("signal")
        if sig is None:
            continue
        key = (
            f"{getattr(sig, 'ticker', '')}|"
            f"{getattr(sig, 'strategy_name', '')}|"
            f"{getattr(sig, 'side', '')}"
        )
        explore_lookup[key] = o

    now = datetime.now(timezone.utc).isoformat()
    rows_written = 0

    # Insert into experiment_decisions. The existing settle_frontier_decisions() at
    # experiments/frontier.py:66 will classify these rows in the next worker pass
    # (it processes all rows WHERE classification IS NULL, regardless of variant_id).
    for order in eval_orders:
        sig = order.get("signal")
        if sig is None:
            continue
        key = (
            f"{getattr(sig, 'ticker', '')}|"
            f"{getattr(sig, 'strategy_name', '')}|"
            f"{getattr(sig, 'side', '')}"
        )
        explore_match = explore_lookup.get(key, {})

        eval_accepted = order.get("reason_skipped") is None
        explore_accepted = (
            explore_match.get("reason_skipped") is None if explore_match else False
        )

        if eval_accepted and explore_accepted:
            delta = "same_accept"
        elif eval_accepted and not explore_accepted:
            delta = "eval_only_accept"
        elif not eval_accepted and explore_accepted:
            delta = "explore_only_accept"
        else:
            delta = "same_reject"

        match_key = f"{getattr(sig, 'ticker', '')}|{getattr(sig, 'target_date', '')}"

        experiment_conn.execute(
            """INSERT INTO experiment_decisions
               (variant_id, run_id, snapshot_id, match_key,
                ticker, city, target_date, strategy_name, side, market_type,
                high_f, low_f, fair_value, market_price, edge, executable_edge,
                executable_price, confidence,
                decision, reason, size_usd,
                official_decision, official_reason, official_size_usd, delta_vs_official,
                created_at)
               VALUES (?,?,?,?, ?,?,?,?,?,?, ?,?,?,?,?,?, ?,?, ?,?,?, ?,?,?,?, ?)""",
            (
                EVAL_VARIANT_ID,
                run_id,
                snapshot_id,
                match_key,
                getattr(sig, "ticker", None),
                getattr(sig, "city", None),
                getattr(sig, "target_date", None),
                getattr(sig, "strategy_name", None),
                getattr(sig, "side", None),
                getattr(sig, "market_type", None),
                getattr(sig, "high_f", None),
                getattr(sig, "low_f", None),
                getattr(sig, "fair_value", None),
                getattr(sig, "market_price", None),
                getattr(sig, "edge", None),
                getattr(sig, "executable_edge", None),
                getattr(sig, "executable_price", None),
                getattr(sig, "confidence", None),
                "ACCEPT" if eval_accepted else "REJECT",
                order.get("reason_skipped"),
                order.get("size_usd", 0),
                "ACCEPT" if explore_accepted else "REJECT",
                explore_match.get("reason_skipped"),
                explore_match.get("size_usd", 0),
                delta,
                now,
            ),
        )
        rows_written += 1

    experiment_conn.commit()

    elapsed_ms = (time.monotonic() - t0) * 1000

    if elapsed_ms > EVAL_REPLAY_DISABLE_MS:
        record_overrun(cycle_number)
    else:
        reset_overrun_counter()

    return {
        "skipped": False,
        "elapsed_ms": elapsed_ms,
        "rows_written": rows_written,
        "warning": elapsed_ms > EVAL_REPLAY_WARN_MS,
    }
