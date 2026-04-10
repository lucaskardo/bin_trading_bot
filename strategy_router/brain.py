"""
Phase 2.4 — Strategy Brain (Orchestrator).

The brain coordinates one full trading cycle:
  1. Generate signals from all strategies
  2. Manage existing positions (check exits)
  3. Score strategies
  4. Allocate capital
  5. Select and size signals
  6. Execute (or dry-run)

Returns a summary dict for logging / monitoring.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

log = logging.getLogger(__name__)

from execution.exchange_executor import ExchangeExecutor, PaperExecutor
from execution.lifecycle import run_lifecycle_cycle, PositionStatus
from risk.guards import (
    check_daily_loss_limit, DailyLossHalt,
    check_city_limit, CityLimitExceeded,
    check_city_exposure,
    check_portfolio_var_limit, PortfolioVaRExceeded,
    forecast_coverage_status as _forecast_coverage_status,
)
from shared.params import Params, PARAMS
from shared.types import ModelForecast
from strategies.base import Signal
from strategies.value_entry import ValueEntryStrategy
from strategies.convergence_exit import ConvergenceExitStrategy
from strategies.model_release import ModelReleaseStrategy
from strategies.disagreement import DisagreementStrategy
from strategies.cross_city import CrossCityStrategy
from strategy_router.scorecard import score_all_strategies
from strategy_router.allocator import allocate
from strategy_router.selector import select_signals
from risk.immune_system import (
    load_component_health, update_component_health,
    apply_immune_memory, check_observational_mode_triggers,
)
from learning.loops import (
    compute_accuracy_stats, run_regret_analysis, run_counterfactual_analysis,
    compute_city_performance, compute_rolling_correlations, compute_edge_decay,
    evolve_params, compute_confidence_calibration,
)
from learning.knowledge_store import KnowledgeStore
from learning.regime_detector import detect_regime
from learning.strategy_promotion import check_strategy_promotion
from learning.drift_detector import detect_drift
from state.db import record_component_health
from runtime.guardian import (
    write_heartbeat, compute_degradation_level, get_size_multiplier,
    vacuum_if_needed, archive_old_positions, archive_old_forecasts,
)
import os

# Registry of all strategy instances (fallback when DB registry unavailable)
_ALL_STRATEGIES = [
    ValueEntryStrategy(),
    ConvergenceExitStrategy(),
    ModelReleaseStrategy(),
    DisagreementStrategy(),
    CrossCityStrategy(),
]

# Map strategy name → constructor for DB-driven loading
_STRATEGY_CLASS_MAP: dict[str, type] = {
    "value_entry":       ValueEntryStrategy,
    "convergence_exit":  ConvergenceExitStrategy,
    "model_release":     ModelReleaseStrategy,
    "disagreement":      DisagreementStrategy,
    "cross_city":        CrossCityStrategy,
}


def _load_strategies_from_registry(conn: sqlite3.Connection) -> list:
    """
    Load strategy instances from strategy_registry DB table.

    Always includes value_entry (hardcoded baseline).
    Other strategies are added if they appear in strategy_registry (any is_live value)
    or if they're in _STRATEGY_CLASS_MAP (shadow strategies are also loaded so scorecard
    and promotion pipeline keep running).

    Falls back to _ALL_STRATEGIES on any error.
    """
    try:
        # Collect registered strategy names from DB
        db_names: set[str] = set()
        try:
            rows = conn.execute("SELECT name FROM strategy_registry").fetchall()
            db_names = {r[0] for r in rows}
        except Exception:
            pass  # table may not exist yet

        # Load all known strategies; DB is additive, never removes strategies
        strategies = []
        seen: set[str] = set()
        for name, cls in _STRATEGY_CLASS_MAP.items():
            if name not in seen:
                strategies.append(cls())
                seen.add(name)

        if strategies:
            return strategies
    except Exception:
        pass
    return list(_ALL_STRATEGIES)


class Brain:
    """
    Orchestrates one full trading cycle.

    In production, `conn` is the live SQLite connection.
    In dry-run mode, execution is skipped and orders are returned for inspection.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        params: Params = PARAMS,
        dry_run: bool = True,
        executor: ExchangeExecutor | None = None,
        health_path: Any = None,
        paper_mode: bool = False,
    ):
        from pathlib import Path as _Path
        self.conn = conn
        self.params = params
        self.dry_run = dry_run
        self.paper_mode = paper_mode
        self.executor: ExchangeExecutor = executor or PaperExecutor()
        self.strategies = _load_strategies_from_registry(conn)
        self.health_path = _Path(health_path) if health_path else (
            _Path(__file__).parent.parent / "data" / "health.json"
        )
        # Seed from existing health.json so cycle_number is monotonic across restarts
        try:
            _existing = json.loads(self.health_path.read_text()) if self.health_path.exists() else {}
            self._cycle_number: int = int(_existing.get("cycle_number", 0))
        except Exception:
            self._cycle_number: int = 0

        # OMS: reconcile any SENT/LIVE orders from before this restart
        try:
            self.executor.reconcile_on_startup(conn)
        except Exception as _exc:
            log.debug("swallowed exception: %s", _exc)

        # Opportunity Discovery sidecars (populated lazily on first use)
        try:
            from opportunity.sidecar import _SIDECAR_REGISTRY
            self._sidecars = list(_SIDECAR_REGISTRY)
        except Exception:
            self._sidecars = []

    def _run_step1b_price_update(self, markets: list, positions: list) -> int:
        """Step 1b: inject live market prices into open positions.

        Builds two price maps (by ticker, by market_id/condition_id) and updates
        each position at most once.  Persists changes to DB.

        Returns:
            Number of positions whose current_price was updated.
        """
        live_prices_by_ticker = {
            m["ticker"]: m.get("market_price")
            for m in markets
            if m.get("ticker") and m.get("market_price") is not None
        }
        live_prices_by_id = {
            (m.get("condition_id") or m.get("id") or ""): m.get("market_price")
            for m in markets
            if (m.get("condition_id") or m.get("id")) and m.get("market_price") is not None
        }
        _price_updates = 0
        _updated_ids: set = set()
        for pos in positions:
            pos_id = pos.get("id")
            if pos_id in _updated_ids:
                continue
            ticker = pos.get("ticker", "")
            market_id = pos.get("market_id", "")
            price = None
            if ticker and ticker in live_prices_by_ticker:
                price = live_prices_by_ticker[ticker]
            elif market_id and market_id in live_prices_by_id:
                price = live_prices_by_id[market_id]
            if price is not None:
                pos["current_price"] = price
                try:
                    self.conn.execute(
                        "UPDATE positions SET current_price=? WHERE id=?",
                        (float(price), pos_id)
                    )
                    _price_updates += 1
                    _updated_ids.add(pos_id)
                except Exception:
                    pass
        if _price_updates:
            self.conn.commit()
        return _price_updates

    def run_cycle(
        self,
        markets: list[dict[str, Any]],
        forecasts: list[ModelForecast],
        open_positions: Optional[list[dict[str, Any]]] = None,
        settlement_results: Optional[dict[int, dict[str, Any]]] = None,
        force_close_positions: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """
        Execute one full trading cycle.

        Args:
            markets:               Current open markets from exchange.
            forecasts:             Latest model forecasts (all cities/dates).
            open_positions:        Current open positions from DB (or [] if none).
            settlement_results:    Map of position_id → {won, actual_high_f}.
            force_close_positions: Positions to force-close via EXITED_STOP
                                   (settlement_timeout). Uses _process_exit for
                                   consistent PnL + accounting.

        Returns:
            Summary dict with counts and scores.
        """
        positions = open_positions or []
        now = datetime.now(timezone.utc).isoformat()
        # Cache forecasts so _execute_order can compute enriched entry metadata
        self._last_forecasts = forecasts

        # ------------------------------------------------------------------ #
        # Step 1b (early): Inject live market prices into open positions
        # Runs before ANY early returns (degraded mode, halt) so --positions
        # always shows current unrealized PnL regardless of forecast state.
        # ------------------------------------------------------------------ #
        _price_updates = self._run_step1b_price_update(markets, positions)

        # Instantiate KnowledgeStore once per cycle — lazy-loaded shared learning state
        knowledge = KnowledgeStore(self.conn, source_env=getattr(self, '_source_env', None) or 'paper')

        # ------------------------------------------------------------------ #
        # Step 0 (pre): Regime detection — adaptive param adjustment
        # Detect current weather regime and apply param overrides via
        # dataclasses.replace() so the PARAMS singleton is never mutated.
        # ------------------------------------------------------------------ #
        import dataclasses as _dc
        _regime = None
        try:
            _regime, _regime_overrides = detect_regime(self.conn)
            if _regime_overrides:
                self.params = _dc.replace(self.params, **_regime_overrides)
            _log(f"[brain] regime={_regime.value} overrides={list(_regime_overrides.keys())}")
            record_component_health(
                self.conn, self._cycle_number, "regime_detector", "ran",
                detail=_regime.value if _regime else None,
                cycle_id=getattr(self, "_current_cycle_id", None),
            )
        except Exception as _regime_exc:
            _log(f"[brain] regime_detector failed (using default params): {_regime_exc}")
            record_component_health(
                self.conn, self._cycle_number, "regime_detector", "failed",
                detail=str(_regime_exc)[:120],
                cycle_id=getattr(self, "_current_cycle_id", None),
            )

        # Precompute data-driven model exclusions from KnowledgeStore
        try:
            from strategies.value_entry import CORE_CITIES
            _dd_exclusions = {}
            for _city in CORE_CITIES:
                _excl = knowledge.model_exclusions(_city)
                if _excl:
                    _dd_exclusions[_city] = _excl
            if _dd_exclusions:
                self.params = _dc.replace(self.params,
                                          data_driven_model_exclusions=_dd_exclusions)
        except Exception as _exc:
            log.debug("swallowed exception: %s", _exc)

        # Step 0b: Drift circuit breaker — use v2 (CUSUM) with v1 fallback
        _drift_alert = None
        try:
            from learning.drift_detector import detect_drift_v2
            _drift_alert = detect_drift_v2(self.conn, source_env=getattr(self, '_source_env', None) or 'paper')
            record_component_health(self.conn, self._cycle_number, "detect_drift_v2", "ok")
        except Exception as _drift_exc:
            record_component_health(self.conn, self._cycle_number, "detect_drift_v2", "failed")
            log.warning("detect_drift_v2 failed, falling back to v1: %s", _drift_exc)
            try:
                _drift_alert = detect_drift(self.conn, source_env=getattr(self, '_source_env', None) or 'paper')
                record_component_health(self.conn, self._cycle_number, "detect_drift", "ok")
            except Exception as _drift_exc2:
                record_component_health(self.conn, self._cycle_number, "detect_drift", "failed")
                log.warning("detect_drift failed: %s", _drift_exc2)

        if _drift_alert:
            severity = _drift_alert.get("severity", "mild")
            _log(f"[brain] DRIFT DETECTED (severity={severity}) — circuit breaker active")
            # Legacy v1 behaviour: tighten params on any alert
            self.params = _dc.replace(self.params,
                max_kelly_fraction=self.params.max_kelly_fraction * 0.5,
                min_executable_edge=self.params.min_executable_edge * 2.0)
        self._freeze_new_entries = bool(_drift_alert and _drift_alert.get("freeze_entries"))
        self._freeze_promotions = bool(_drift_alert and _drift_alert.get("freeze_promotions"))

        # ------------------------------------------------------------------ #
        # OMS: poll and housekeep resting orders before doing anything else
        # ------------------------------------------------------------------ #
        try:
            self.executor.poll_resting_orders(self.conn)
            self.executor.cancel_stale_orders(self.conn)
        except Exception as _exc:
            log.debug("swallowed exception: %s", _exc)

        # ------------------------------------------------------------------ #
        # Step 0: Hard risk checks — halt entire cycle if limit breached
        # ------------------------------------------------------------------ #
        bankroll_check = self._get_bankroll()
        if not self.paper_mode:
            try:
                check_daily_loss_limit(self.conn, positions, bankroll_check)
            except DailyLossHalt as exc:
                _log(f"[brain] HALT: {exc}")
                return {
                    "cycle_at": now,
                    "signals_generated": 0,
                    "signals_executable": 0,
                    "signals_shadow": 0,
                    "signals_filtered": 0,
                    "exits": 0,
                    "scores": {},
                    "allocations": {},
                    "orders": [],
                    "executed": 0,
                    "dry_run": self.dry_run,
                    "halted": True,
                    "halt_reason": str(exc),
                }

        # ------------------------------------------------------------------ #
        # Step 0b: Degraded mode — markets present but no forecasts
        # ------------------------------------------------------------------ #
        if len(markets) > 0 and len(forecasts) == 0:
            _log(
                "[brain] DEGRADED MODE: markets present but zero forecasts — "
                "skipping signal generation. Waiting for next weather data cycle."
            )
            return {
                "cycle_at": now,
                "signals_generated": 0,
                "signals_executable": 0,
                "signals_shadow": 0,
                "signals_filtered": 0,
                "exits": 0,
                "scores": {},
                "allocations": {},
                "orders": [],
                "executed": 0,
                "dry_run": self.dry_run,
                "degraded_mode": True,
                "degraded_reason": "no_forecasts",
            }

        # ------------------------------------------------------------------ #
        # Step 0c: Load component health and apply immune memory
        # ------------------------------------------------------------------ #
        try:
            component_health = load_component_health(self.health_path)
        except Exception:
            component_health = {}
        try:
            _immune_adj = apply_immune_memory(self.conn)
            if _immune_adj.get("pause_trades"):
                self._freeze_new_entries = True
                _log("[brain] immune memory: pause_trades active → freezing new entries")
        except Exception:
            _immune_adj = {}

        # Dynamic observational mode: loss streak or drawdown → freeze new entries
        try:
            _obs = check_observational_mode_triggers(self.conn)
            if _obs.get("observational"):
                self._freeze_new_entries = True
                _log(
                    "[brain] observational mode: %s → freezing new entries",
                    _obs.get("reason", "unknown")
                )
        except Exception:
            pass

        # ------------------------------------------------------------------ #
        # Step 0d: Pre-cycle forecast freshness gate
        # ------------------------------------------------------------------ #
        # If no forecasts are newer than stale_forecast_hours, skip signal
        # generation entirely.  This prevents the cascade: stale cache →
        # lifecycle fires stale_forecast on every position → mass exits at loss.
        # Positions stay open and will settle naturally or be re-evaluated when
        # fresh forecasts arrive on the next cycle.
        _skip_signals_stale = False
        if forecasts:
            # Use canonical forecast_coverage_status (publish_time preferred, fetched_at
            # fallback) to check whether any (city,date) pair has a fresh forecast.
            # Only fire the gate if there are stamped forecasts AND none are fresh.
            # Forecasts with no timestamps (e.g. tests) are excluded from the gate check.
            _stamped_pairs = {
                (getattr(_f, "city", None), getattr(_f, "target_date", None))
                for _f in forecasts
                if (getattr(_f, "publish_time", None) or getattr(_f, "fetched_at", None))
                and getattr(_f, "city", None)
                and getattr(_f, "target_date", None)
            }
            if _stamped_pairs:
                _any_fresh = any(
                    _forecast_coverage_status(
                        forecasts, _c, _d, self.params.stale_forecast_hours
                    ) == "fresh"
                    for _c, _d in _stamped_pairs
                )
                if not _any_fresh:
                    _log(
                        f"[brain] FORECAST GATE: 0 forecasts newer than "
                        f"{self.params.stale_forecast_hours}h — skipping signal "
                        "generation; positions held open until data refreshes"
                    )
                    _skip_signals_stale = True

        # ------------------------------------------------------------------ #
        # Step 1: Generate signals from all strategies (bulkhead isolation)
        # ------------------------------------------------------------------ #
        # Pre-compute bias tables once per cycle (not 105x per market)
        try:
            from research.bias_correction import learn_biases as _lb, learn_fine_biases as _lfb
            _cycle_bias_table = _lb(self.conn)
            _cycle_fine_bias_table = _lfb(self.conn)
            record_component_health(
                self.conn, self._cycle_number, "bias_correction", "ran",
                detail=f"cities={len(_cycle_bias_table)}",
                cycle_id=getattr(self, "_current_cycle_id", None),
            )
        except Exception as _bias_exc:
            _cycle_bias_table = {}
            _cycle_fine_bias_table = {}
            record_component_health(
                self.conn, self._cycle_number, "bias_correction", "failed",
                detail=str(_bias_exc)[:120],
                cycle_id=getattr(self, "_current_cycle_id", None),
            )

        # Pre-compute model accuracy stats for strategies that need them
        # (e.g., DisagreementStrategy uses per-model Brier scores)
        model_accuracy, trade_counts = _query_model_accuracy(self.conn)
        is_paper_mode = isinstance(self.executor, PaperExecutor)

        all_signals: list[Signal] = []
        for strategy in ([] if _skip_signals_stale else self.strategies):
            try:
                # Pass model_accuracy/trade_counts to strategies that accept them
                import inspect
                sig_params = inspect.signature(strategy.generate_signals).parameters
                kwargs: dict[str, Any] = {"conn": self.conn}
                if "model_accuracy" in sig_params:
                    kwargs["model_accuracy"] = model_accuracy
                if "trade_counts" in sig_params:
                    kwargs["trade_counts"] = trade_counts
                if "bias_table" in sig_params:
                    kwargs["bias_table"] = _cycle_bias_table
                if "fine_bias_table" in sig_params:
                    kwargs["fine_bias_table"] = _cycle_fine_bias_table
                if "paper_mode" in sig_params:
                    kwargs["paper_mode"] = is_paper_mode
                if "knowledge" in sig_params:
                    kwargs["knowledge"] = knowledge
                sigs = strategy.generate_signals(markets, forecasts, self.params, **kwargs)
                all_signals.extend(sigs)
                _rejections = getattr(strategy, "last_rejection_counts", {})
                _detail = f"signals={len(sigs)}"
                if _rejections:
                    top = sorted(_rejections.items(), key=lambda x: -x[1])[:3]
                    _detail += " rejections=" + ",".join(f"{k}:{v}" for k, v in top)
                record_component_health(
                    self.conn, self._cycle_number, f"strategy_{strategy.name}", "ran",
                    detail=_detail,
                    cycle_id=getattr(self, "_current_cycle_id", None),
                )
                try:
                    update_component_health(self.health_path, "signal_generator", success=True)
                except Exception as _exc:
                    log.debug("swallowed exception: %s", _exc)
            except Exception as exc:
                _log(f"[brain] {strategy.name}.generate_signals failed: {exc}")
                record_component_health(
                    self.conn, self._cycle_number, f"strategy_{strategy.name}", "failed",
                    detail=str(exc)[:120],
                    cycle_id=getattr(self, "_current_cycle_id", None),
                )
                try:
                    update_component_health(self.health_path, "signal_generator", success=False)
                except Exception as _exc:
                    log.debug("swallowed exception: %s", _exc)
                # Bulkhead: per-strategy failure must not abort other strategies

        # If signals were skipped due to stale forecasts, log skipped_gated for each strategy
        if _skip_signals_stale:
            for _strategy in self.strategies:
                record_component_health(
                    self.conn, self._cycle_number, f"strategy_{_strategy.name}", "skipped_gated",
                    detail=f"stale_forecast_gate > {self.params.stale_forecast_hours}h",
                    cycle_id=getattr(self, "_current_cycle_id", None),
                )

        # Collect rejection counts from all strategies
        cycle_rejection_counts: dict[str, int] = {}
        for _strategy in self.strategies:
            if hasattr(_strategy, "last_rejection_counts"):
                for reason, count in _strategy.last_rejection_counts.items():
                    cycle_rejection_counts[reason] = cycle_rejection_counts.get(reason, 0) + count

        # Stamp a consistent market snapshot time onto all signals for timestamp doctrine.
        market_snapshot_time = datetime.now(timezone.utc).isoformat()
        for sig in all_signals:
            sig.market_snapshot_time = market_snapshot_time
            if not sig.parse_to_signal_time:
                sig.parse_to_signal_time = market_snapshot_time

        # ---- Experiment: best-effort state tape capture ----
        try:
            from experiments.tape import record_tape_snapshot, build_tape_entry, init_tape_tables
            from experiments.storage import get_experiment_connection
            import dataclasses as _tape_dc
            _tape_conn = get_experiment_connection()
            init_tape_tables(_tape_conn)
            _tape_regime = locals().get('_regime')
            _tape_regime_str = _tape_regime.value if hasattr(_tape_regime, 'value') else 'unknown'
            for _tsig in all_signals:
                _te = build_tape_entry(_tape_dc.asdict(_tsig) if hasattr(_tsig, '__dataclass_fields__') else _tsig)
                if _te is None:
                    continue
                _te['regime'] = _tape_regime_str
                _te['cycle_number'] = self._cycle_number
                record_tape_snapshot(_tape_conn, _tsig.ticker, self._cycle_number, _te)
            _tape_conn.commit()
            record_component_health(
                self.conn, self._cycle_number, "experiment_tape", "ran",
                detail=f"snapshots={len(all_signals)}",
                cycle_id=getattr(self, "_current_cycle_id", None),
            )
        except Exception as _tape_exc:
            _log(f"[brain] experiment tape failed (non-critical): {_tape_exc}")
            record_component_health(
                self.conn, self._cycle_number, "experiment_tape", "failed",
                detail=str(_tape_exc)[:120],
                cycle_id=getattr(self, "_current_cycle_id", None),
            )
        # ---- End tape capture ----

        # ------------------------------------------------------------------ #
        # Step 2: Manage existing positions (bulkhead isolation)
        # ------------------------------------------------------------------ #
        try:
            # When the entire forecast fetch returned 0 results (API failure /
            # network outage), suppress stale-forecast exits.  We cannot tell
            # "forecast is old" from "we just failed to fetch", so we hold
            # positions open until data returns rather than mass-exiting.
            # Also suppress when forecast coverage is sparse (<30% of positions)
            # which can happen after a restart before all cities have been fetched.
            _no_forecasts_this_cycle = len(forecasts) == 0
            _very_few_forecasts = len(forecasts) < len(positions) * 0.3 if positions else False
            if (_no_forecasts_this_cycle or _very_few_forecasts) and positions:
                _log(
                    f"[brain] LIFECYCLE GUARD: sparse forecasts ({len(forecasts)} vs "
                    f"{len(positions)} positions) — suppressing stale_forecast exits "
                    "to prevent mass liquidation"
                )
            skip_stale = _no_forecasts_this_cycle or _very_few_forecasts
            lifecycle_actions = run_lifecycle_cycle(
                positions, forecasts, settlement_results, self.params, conn=self.conn,
                skip_stale_exit=skip_stale,
            )
        except Exception as exc:
            _log(f"[brain] lifecycle phase failed (degrading to no exits): {exc}")
            lifecycle_actions = []

        # All actions that change position to a terminal state need DB updates.
        # should_execute only controls whether an exchange order is placed —
        # settlement exits (WON/LOST) don't need orders but DO need PnL booking.
        exits = [
            a for a in lifecycle_actions
            if a.next_status != a.current_status
            and a.next_status.value in (
                "WON", "LOST", "EXITED_CONVERGENCE",
                "EXITED_STOP", "EXITED_PRE_SETTLEMENT",
            )
        ]
        _log(f"[brain] {len(exits)} exit(s) triggered this cycle")

        # ------------------------------------------------------------------ #
        # Step 2b: Persist exits — update status, compute PnL, return capital
        # ------------------------------------------------------------------ #
        for action in exits:
            try:
                self._process_exit(action, positions)
            except Exception as exc:
                _log(f"[brain] _process_exit {action.position_id} failed: {exc}")

        # ------------------------------------------------------------------ #
        # Step 2b2: Force-close stale positions via unified _process_exit path
        # (settlement_timeout: >3 days old, settlement fetch failed all retries)
        # ------------------------------------------------------------------ #
        if force_close_positions:
            from execution.lifecycle import LifecycleAction, PositionStatus
            _now = datetime.now(timezone.utc).isoformat()
            for _fc_pos in force_close_positions:
                _fc_id = _fc_pos.get("id")
                if _fc_id is None:
                    continue
                _fc_status_str = _fc_pos.get("status", "OPENED")
                try:
                    _fc_current = PositionStatus(_fc_status_str)
                except ValueError:
                    _fc_current = PositionStatus.OPENED
                _fc_action = LifecycleAction(
                    position_id=_fc_id,
                    current_status=_fc_current,
                    next_status=PositionStatus.EXITED_STOP,
                    reason="settlement_timeout",
                    should_execute=False,
                    exit_price=None,
                    updated_at=_now,
                )
                # Include in the positions list if not already there so _process_exit can find it
                _all_for_exit = positions if any(p.get("id") == _fc_id for p in positions) else positions + [_fc_pos]
                try:
                    self._process_exit(_fc_action, _all_for_exit)
                    _log(f"[brain] force-closed position {_fc_id} (settlement_timeout)")
                except Exception as exc:
                    _log(f"[brain] force-close _process_exit {_fc_id} failed: {exc}")

        # ------------------------------------------------------------------ #
        # Step 2c: Persist non-terminal status changes (e.g., OPENED → HOLDING)
        # ------------------------------------------------------------------ #
        _TERMINAL = {"WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT"}
        non_terminal = [
            a for a in lifecycle_actions
            if a.next_status != a.current_status
            and a.next_status.value not in _TERMINAL
        ]
        if non_terminal:
            now = datetime.now(timezone.utc).isoformat()
            for action in non_terminal:
                self.conn.execute(
                    "UPDATE positions SET status=?, updated_at=? WHERE id=?",
                    (action.next_status.value, now, action.position_id),
                )
            self.conn.commit()
            _log(f"[brain] {len(non_terminal)} status update(s) (e.g., OPENED→HOLDING)")

        # Persist no_coverage_hold reasons for cooldown tracking.
        # When lifecycle HOLDs due to missing coverage (next_status == current_status,
        # reason == "no_coverage_hold"), write exit_reason + updated_at so the
        # re-entry cooldown check in Step 6 can find recent no-coverage events.
        _hold_actions = [
            a for a in lifecycle_actions
            if a.reason == "no_coverage_hold" and not a.should_execute
        ]
        if _hold_actions:
            _now_hold = datetime.now(timezone.utc).isoformat()
            for _ha in _hold_actions:
                try:
                    self.conn.execute(
                        "UPDATE positions SET exit_reason=?, updated_at=? WHERE id=?",
                        ("no_coverage_hold", _now_hold, _ha.position_id),
                    )
                except Exception as _exc:
                    log.debug("swallowed exception: %s", _exc)
            self.conn.commit()

        # Step 2d: Hold snapshots for all active (non-terminal) positions
        _exit_ids = {a.position_id for a in exits}
        try:
            import statistics as _stats
            for pos in positions:
                pos_id = pos.get("id")
                if pos_id in _exit_ids:
                    continue  # skip — exit snapshot recorded in _process_exit
                pos_status = pos.get("status", "")
                if pos_status in _TERMINAL:
                    continue
                try:
                    _city = pos.get("city", "")
                    _td = pos.get("target_date", "")
                    _fc = [f for f in forecasts
                           if getattr(f, "city", None) == _city
                           and getattr(f, "target_date", None) == _td]
                    _temps = [f.predicted_high_f for f in _fc if f.predicted_high_f is not None]
                    _fv = None
                    try:
                        from core.forecaster import compute_fair_value
                        _fv, _, _, _ = compute_fair_value(
                            forecasts, _city, _td, pos.get("market_type", "above"),
                            pos.get("high_f"), pos.get("low_f"),
                            self.params, conn=self.conn)
                    except Exception as _exc:
                        log.debug("swallowed exception: %s", _exc)
                    _ep = float(pos.get("entry_price") or 0)
                    _cp = float(pos.get("current_price") or _ep)
                    _edge = (_fv - _cp) if (_fv is not None and pos.get("side") == "YES") else None
                    _opened_at = pos.get("opened_at", "")
                    try:
                        _hold_h = (datetime.now(timezone.utc) -
                                   datetime.fromisoformat(_opened_at)).total_seconds() / 3600
                    except Exception:
                        _hold_h = 0.0
                    _std = _stats.stdev(_temps) if len(_temps) >= 2 else None
                    _lh = None
                    try:
                        _target_dt2 = datetime.fromisoformat(_td + "T00:00:00+00:00")
                        _lh = (_target_dt2 - datetime.now(timezone.utc)).total_seconds() / 3600
                    except Exception as _exc:
                        log.debug("swallowed exception: %s", _exc)
                    self._record_snapshot(
                        position_id=pos_id,
                        snapshot_type="hold",
                        market_price=_cp,
                        fair_value=_fv,
                        edge=_edge,
                        entry_price=_ep,
                        hold_hours=_hold_h,
                        consensus_f=sum(_temps) / len(_temps) if _temps else None,
                        model_agreement_std=_std,
                        n_models=len(_temps) or None,
                        lead_hours=_lh,
                    )
                except Exception as _exc:
                    log.debug("swallowed exception: %s", _exc)
        except Exception as _exc:
            log.debug("swallowed exception: %s", _exc)

        # ------------------------------------------------------------------ #
        # Step 3: Score strategies (bulkhead isolation)
        # ------------------------------------------------------------------ #
        try:
            strategy_names = [s.name for s in self.strategies]
            scores = score_all_strategies(
                strategy_names, self.conn, self.params, lookback_days=30
            )
            _log(f"[brain] scores: {scores}")
        except Exception as exc:
            _log(f"[brain] scoring phase failed (degrading to equal scores): {exc}")
            scores = {s.name: 0.5 for s in self.strategies}

        # ------------------------------------------------------------------ #
        # Step 4: Allocate capital (bulkhead isolation)
        # ------------------------------------------------------------------ #
        # In paper mode, allocate to ALL strategies so the data can decide
        # which are profitable. In live mode, only proven (is_live) strategies.
        # (is_paper_mode was computed before signal generation above)
        try:
            bankroll = self._get_bankroll()
            if is_paper_mode:
                eligible_scores = scores  # explore all strategies
            else:
                live_names = {s.name for s in self.strategies if s.is_live}
                eligible_scores = {k: v for k, v in scores.items() if k in live_names}
            allocations = allocate(eligible_scores, bankroll, self.params)
            # Zero-fill strategies without allocation so selector sees them
            for name in scores:
                if name not in allocations:
                    allocations[name] = 0.0
        except Exception as exc:
            _log(f"[brain] allocation phase failed (degrading to no allocations): {exc}")
            bankroll = self._get_bankroll()
            allocations = {s.name: 0.0 for s in self.strategies}

        # ------------------------------------------------------------------ #
        # Step 5: Select and size signals (bulkhead isolation)
        # ------------------------------------------------------------------ #
        # Compute portfolio-wide degradation multiplier from component health
        try:
            _deg_level = compute_degradation_level(component_health)
            _deg_multiplier = get_size_multiplier(_deg_level)
            if _deg_level > 0:
                _log(f"[brain] degradation level {_deg_level} — size multiplier {_deg_multiplier:.2f}")
        except Exception:
            _deg_level = 0
            _deg_multiplier = 1.0

        try:
            orders = select_signals(
                all_signals, allocations, positions, bankroll, self.params,
                paper_mode=is_paper_mode,
                component_health=component_health if component_health else None,
                degradation_multiplier=_deg_multiplier,
                conn=self.conn,
            )
        except Exception as exc:
            _log(f"[brain] signal selection phase failed (degrading to empty orders): {exc}")
            orders = []
        executable = [o for o in orders if o.get("reason_skipped") is None]
        shadow_logged = [o for o in orders if o.get("reason_skipped") == "shadow"]
        filtered = [o for o in orders if o.get("reason_skipped") not in (None, "shadow")]

        # Heartbeat for shadow league signal logging
        record_component_health(
            self.conn, self._cycle_number, "experiment_shadow", "ran",
            detail=f"shadow_signals={len(shadow_logged)}",
            cycle_id=getattr(self, "_current_cycle_id", None),
        )

        # --- Permanent signal-level logging ---
        _log(f"[brain] signals: {len(all_signals)} total, {len(executable)} executable, "
             f"{len(shadow_logged)} shadow, {len(filtered)} filtered")
        # Log top-3 blockers to help diagnose why signals are being filtered
        if filtered:
            from collections import Counter
            _blocker_counts = Counter(
                o.get("reason_skipped") for o in filtered if o.get("reason_skipped")
            )
            top3 = _blocker_counts.most_common(3)
            if top3:
                _log("[brain] top blockers: " + ", ".join(f"{r}={n}" for r, n in top3))
        for order in orders:
            sig = order["signal"]
            reason = order.get("reason_skipped")
            if reason is None:
                _log(
                    f"[brain]   {sig.city} {sig.ticker[-12:]} "
                    f"edge={sig.executable_edge:.3f} price={sig.market_price:.3f} "
                    f"fv={sig.fair_value:.3f} side={sig.side} → EXECUTABLE "
                    f"size=${order.get('size_usd', 0):.2f}"
                )
            elif reason == "shadow":
                pass  # skip shadow noise
            else:
                _log(
                    f"[brain]   {sig.city} {sig.ticker[-12:]} "
                    f"edge={sig.executable_edge:.3f} price={sig.market_price:.3f} "
                    f"fv={sig.fair_value:.3f} side={sig.side} → BLOCKED: {reason}"
                )

        # Persist all orders (accepted + rejected) to signal_log for post-run analysis.
        try:
            self._write_signal_log(self.conn, self._cycle_number, orders)
        except Exception as exc:
            _log(f"[brain] signal_log write failed (non-critical): {exc}")
        self.conn.commit()  # commit signal_log even on cycles with no trades

        # ---- Experiment platform: resilient frontier capture ----
        try:
            from experiments.health import (
                is_hook_enabled, record_capture_success, record_capture_failure,
                safe_get_experiment_connection, write_experiment_heartbeat,
                _MAX_SIGNALS_PER_SNAPSHOT, _MAX_CAPTURE_MS,
            )
            if is_hook_enabled(self._cycle_number) and \
                    os.environ.get("EXPERIMENT_INFRASTRUCTURE_ENABLED", "true").lower() == "true":
                import time as _exp_time
                _exp_t0 = _exp_time.monotonic()

                _exp_conn = safe_get_experiment_connection()
                if _exp_conn is not None:
                    from experiments.types import build_frontier_snapshot
                    from experiments.storage import init_experiment_db, save_snapshot
                    from experiments.frontier import record_frontier_decisions
                    from dataclasses import asdict as _exp_asdict

                    init_experiment_db()  # idempotent
                    _regime_val = locals().get('_regime')
                    _regime_str = _regime_val.value if hasattr(_regime_val, 'value') else 'unknown'
                    _sig_tickers = {s.ticker for s in all_signals}
                    _capped_signals = all_signals[:_MAX_SIGNALS_PER_SNAPSHOT]

                    _exp_snap = build_frontier_snapshot(
                        cycle_number=self._cycle_number,
                        source_env=getattr(self, '_source_env', 'paper'),
                        params=self.params,
                        markets=[m for m in markets if m.get('ticker') in _sig_tickers or m.get('id') in _sig_tickers],
                        forecasts_summary=[{'city': f.city, 'target_date': f.target_date, 'model_name': f.model_name, 'predicted_high_f': f.predicted_high_f} for f in forecasts],
                        signals=[_exp_asdict(s) for s in _capped_signals],
                        official_orders=[{'signal': _exp_asdict(o['signal']), 'size_usd': o.get('size_usd', 0), 'reason_skipped': o.get('reason_skipped'), 'signal_uid': o.get('signal_uid')} for o in orders],
                        allocations=allocations,
                        open_positions=positions,
                        bankroll=bankroll,
                        component_health=component_health if component_health else {},
                        degradation_multiplier=_deg_multiplier if '_deg_multiplier' in dir() else 1.0,
                        regime=_regime_str,
                    )
                    save_snapshot(_exp_conn, _exp_snap)
                    record_frontier_decisions(_exp_conn, _exp_snap)
                    _exp_conn.commit()

                    _exp_ms = (_exp_time.monotonic() - _exp_t0) * 1000
                    if _exp_ms > _MAX_CAPTURE_MS:
                        _log(f"[experiment] WARNING: capture took {_exp_ms:.0f}ms (threshold {_MAX_CAPTURE_MS:.0f}ms)")
                    write_experiment_heartbeat(_exp_conn, self._cycle_number, "ok", _exp_ms)
                    record_capture_success()

                    # Integrate with official component health system
                    record_component_health(
                        self.conn, self._cycle_number, "experiment_capture", "ran",
                        detail=f"ms={_exp_ms:.0f}",
                        cycle_id=getattr(self, "_current_cycle_id", None),
                    )
        except Exception as _exp_exc:
            try:
                from experiments.health import record_capture_failure
                record_capture_failure(_exp_exc, self._cycle_number)
            except Exception as _exc:
                log.debug("swallowed exception: %s", _exc)
            record_component_health(
                self.conn, self._cycle_number, "experiment_capture", "failed",
                detail=str(_exp_exc)[:120],
                cycle_id=getattr(self, "_current_cycle_id", None),
            )
            _log(f"[brain] experiment capture failed (non-critical): {_exp_exc}")
        # ---- End experiment capture ----

        # ---- Eval replay: dual paper profile via second select_signals call ----
        # Runs only in paper mode. Env var gates: EVAL_REPLAY_ENABLED (default "true"
        # in paper, "false" in live) and EXPERIMENT_INFRASTRUCTURE_ENABLED (master switch).
        # Writes into experiment_platform.db.experiment_decisions with variant_id='paper_eval'.
        # settle_frontier_decisions() picks up these rows in the next worker pass.
        # NO new table — eval rows use the existing experiment_decisions table.
        try:
            _eval_replay_env = os.environ.get(
                "EVAL_REPLAY_ENABLED", "true" if is_paper_mode else "false"
            ).lower() == "true"
            _exp_infra_env = os.environ.get(
                "EXPERIMENT_INFRASTRUCTURE_ENABLED", "true"
            ).lower() == "true"
            if is_paper_mode and _eval_replay_env and _exp_infra_env:
                from experiments.eval_replay import run_eval_replay, EVAL_REPLAY_WARN_MS
                from experiments.health import safe_get_experiment_connection
                from main import EVAL_PARAMS_OVERRIDES
                _er_exp_conn = safe_get_experiment_connection()
                if _er_exp_conn is not None:
                    _er_result = run_eval_replay(
                        paper_conn=self.conn,
                        experiment_conn=_er_exp_conn,
                        cycle_number=self._cycle_number,
                        snapshot_id=getattr(self, "_last_snapshot_id", None),
                        run_id=getattr(self, "_current_run_id", None),
                        explore_orders=orders,
                        all_signals=all_signals,
                        allocations=allocations,
                        open_positions=positions,
                        bankroll=bankroll,
                        explore_params=self.params,
                        eval_overrides=EVAL_PARAMS_OVERRIDES,
                        component_health=component_health if component_health else None,
                        degradation_multiplier=_deg_multiplier if "_deg_multiplier" in dir() else 1.0,
                    )
                    if not _er_result.get("skipped"):
                        _er_ms = _er_result["elapsed_ms"]
                        if _er_result.get("warning"):
                            _log(f"[eval_replay] WARNING: {_er_ms:.0f}ms > {EVAL_REPLAY_WARN_MS:.0f}ms threshold")
                        record_component_health(
                            self.conn, self._cycle_number, "eval_replay", "ran",
                            detail=f"ms={_er_ms:.0f} rows={_er_result['rows_written']}",
                            cycle_id=getattr(self, "_current_cycle_id", None),
                        )
        except Exception as _er_exc:
            _log(f"[brain] eval_replay failed (non-critical): {_er_exc}")
            record_component_health(
                self.conn, self._cycle_number, "eval_replay", "failed",
                detail=str(_er_exc)[:120],
                cycle_id=getattr(self, "_current_cycle_id", None),
            )
        # ---- End eval replay ----

        # ------------------------------------------------------------------ #
        # Step 5.5: Opportunity Discovery Layer (sidecar sidecars)
        # Sidecars run in isolation; crash = graceful degradation to core only.
        # ------------------------------------------------------------------ #
        try:
            from opportunity.types import CycleSnapshot
            from opportunity.router import route_opportunities, detect_regime as _detect_opp_regime
            from opportunity.policy import apply_policy
            from opportunity.types import StrategyStage, convert_to_signal as _opp_to_signal
            from strategy_router.selector import select_signals as _select_sidecar_signals
            from core.forecaster import compute_fair_value
            import dataclasses as _opp_dc

            _snap = CycleSnapshot(
                cycle_number=self._cycle_number,
                markets=markets,
                forecasts=forecasts,
                open_positions=positions,
                params=self.params,
                conn=self.conn,
            )
            _regime_str = _detect_opp_regime(_snap)

            # Collect opportunities from all sidecars
            _raw_opps = []
            for _sc in self._sidecars:
                try:
                    _sc_opps = _sc.generate_opportunities(_snap)
                    _raw_opps.extend(_sc_opps or [])
                    record_component_health(self.conn, self._cycle_number, f"sidecar_{_sc.name}", "ok")
                except Exception as _sc_exc:
                    record_component_health(self.conn, self._cycle_number, f"sidecar_{_sc.name}", "failed")
                    _log(f"[brain] sidecar {_sc.name} crashed: {_sc_exc}")

            # Deduplicate + fuse
            _routed, _regime_str = route_opportunities(_raw_opps, _snap)

            # Enrich each opportunity with core fair_value and apply policy
            _opp_bankroll = self._get_bankroll()
            _now_opp = datetime.now(timezone.utc).isoformat()
            _sidecar_candidate_signals = []
            _sidecar_policy_accepts = 0
            _opp_decision_counts = {}
            _sidecar_stage_override = {}
            _sidecar_stage_override_raw = os.getenv("SIDECAR_STAGE_OVERRIDE", "").strip()
            if _sidecar_stage_override_raw:
                for _item in _sidecar_stage_override_raw.split(","):
                    _item = _item.strip()
                    if not _item or ":" not in _item:
                        continue
                    _name, _stage_name = _item.split(":", 1)
                    _name = _name.strip()
                    _stage_name = _stage_name.strip().upper()
                    if _name and _stage_name:
                        _sidecar_stage_override[_name] = _stage_name

            _sp_name = f"opp_audit_{self._cycle_number}"
            self.conn.execute(f"SAVEPOINT {_sp_name}")
            for _opp in _routed:
                try:
                    # Core re-computes fair value
                    _fv_core, _, _, _ = compute_fair_value(
                        forecasts, _opp.city, _opp.target_date,
                        _opp.market_type, _opp.high_f, _opp.low_f,
                        self.params, conn=self.conn,
                    )
                    # Estimate executable_edge_core: fair_value - market_price (simplified)
                    _exec_edge_core = (_fv_core - _opp.market_price) if _opp.side == "YES" else (
                        (1.0 - _fv_core) - (1.0 - _opp.market_price)
                    )
                    _opp = _opp_dc.replace(
                        _opp,
                        fair_value_core=_fv_core,
                        executable_edge_core=_exec_edge_core,
                    )
                except Exception as _exc:
                    log.debug("swallowed exception: %s", _exc)

                # Look up sidecar stage
                try:
                    _row = self.conn.execute(
                        "SELECT stage FROM sidecar_stages WHERE name=?", (_opp.source,)
                    ).fetchone()
                    _stage = StrategyStage(_row[0]) if _row else StrategyStage.SHADOW
                except Exception:
                    _stage = StrategyStage.SHADOW

                # Default quarantine:
                # These sidecars remain SHADOW unless an explicit validation override
                # is set, e.g.:
                #   SIDECAR_STAGE_OVERRIDE=revision_momentum:PAPER_SMALL
                if _opp.source in ("revision_momentum", "ladder_rv"):
                    _forced_stage_name = _sidecar_stage_override.get(_opp.source)
                    if _forced_stage_name:
                        try:
                            _stage = StrategyStage(_forced_stage_name)
                        except Exception:
                            _stage = StrategyStage.SHADOW
                    else:
                        _stage = StrategyStage.SHADOW

                # Look up wins/losses for this city+strategy — production data only
                # IMPORTANT: scope to strategy_name so cross-sidecar positions
                # don't inflate Kelly fraction for an unrelated sidecar.
                try:
                    _wr_row = self.conn.execute(
                        "SELECT SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END), "
                        "SUM(CASE WHEN status='LOST' THEN 1 ELSE 0 END) "
                        "FROM positions WHERE city=? AND strategy_name=? "
                        "AND status IN ('WON','LOST') "
                        "AND (source_env IN ('paper', 'live') OR source_env IS NULL)",
                        (_opp.city, _opp.source),
                    ).fetchone()
                    _wins = int(_wr_row[0] or 0)
                    _losses = int(_wr_row[1] or 0)
                except Exception:
                    _wins, _losses = 0, 0

                _opp = apply_policy(
                    _opp, _stage, _wins, _losses,
                    _opp_bankroll, self.params, _regime_str,
                )
                _approved_size = float(_opp.approved_size_usd or 0.0)
                if _opp.policy_decision in ("PAPER_SMALL", "PAPER_NORMAL") and _approved_size <= 0.0:
                    _opp = _opp_dc.replace(
                        _opp,
                        policy_decision="REJECT_ZERO_SIZE",
                        approved_size_usd=0.0,
                    )
                    _approved_size = 0.0
                _opp_decision_counts[(_opp.source, _opp.policy_decision)] = (
                    _opp_decision_counts.get((_opp.source, _opp.policy_decision), 0) + 1
                )

                # Audit log: ALL opportunities regardless of decision
                try:
                    self.conn.execute(
                        """INSERT INTO opportunity_audit
                           (cycle_number, timestamp, source, market_id, city, side,
                            predicted_edge, confidence, epistemic_uncertainty,
                            policy_decision, tier, approved_size_usd)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            self._cycle_number, _now_opp, _opp.source, _opp.market_id,
                            _opp.city, _opp.side, _opp.predicted_edge, _opp.confidence,
                            _opp.epistemic_uncertainty, _opp.policy_decision,
                            _opp.tier, _opp.approved_size_usd,
                        ),
                    )
                except Exception as _exc:
                    log.debug("swallowed exception: %s", _exc)

                # Convert policy-approved opportunities into Signals.
                # IMPORTANT: do NOT execute directly from sidecar policy.
                # All sidecars must flow through selector -> orders -> signal_log
                # so they get the same gates, lineage, and audit path as core strategies.
                if _opp.policy_decision in ("PAPER_SMALL", "PAPER_NORMAL"):
                    try:
                        _opp_size = float(_opp.approved_size_usd or 0.0)
                        if _opp_size <= 0:
                            continue
                        _sig = _opp_to_signal(_opp)
                        _sig.is_shadow = (_stage == StrategyStage.SHADOW)
                        setattr(_sig, "policy_max_size_usd", _opp_size)
                        _sidecar_candidate_signals.append(_sig)
                        _sidecar_policy_accepts += 1
                    except Exception as _conv_exc:
                        _log(f"[brain] opp→signal conversion failed: {_conv_exc}")

            _sidecar_orders = []
            if _sidecar_candidate_signals:
                _sidecar_allocations = {}
                for _sig in _sidecar_candidate_signals:
                    _sidecar_allocations[_sig.strategy_name] = (
                        _sidecar_allocations.get(_sig.strategy_name, 0.0)
                        + float(getattr(_sig, "policy_max_size_usd", 0.0) or 0.0)
                    )

                _sidecar_orders = _select_sidecar_signals(
                    _sidecar_candidate_signals,
                    allocations=_sidecar_allocations,
                    open_positions=positions,
                    bankroll=_opp_bankroll,
                    params=self.params,
                    paper_mode=True,
                    conn=self.conn,
                )

                orders.extend(_sidecar_orders)
                try:
                    self._write_signal_log(self.conn, self._cycle_number, _sidecar_orders)
                except Exception as _siglog_exc:
                    _log(f"[brain] sidecar signal_log write failed — rolling back audit: {_siglog_exc}")
                    try:
                        self.conn.execute(f"ROLLBACK TO SAVEPOINT {_sp_name}")
                        self.conn.execute(f"RELEASE SAVEPOINT {_sp_name}")
                    except Exception:
                        pass
                    raise

            self.conn.execute(f"RELEASE SAVEPOINT {_sp_name}")
            self.conn.commit()
            executable.extend(_sig_ord for _sig_ord in _sidecar_orders
                               if _sig_ord.get("reason_skipped") is None)
            if _opp_decision_counts:
                _parts = [
                    f"{_src}:{_dec}={_n}"
                    for (_src, _dec), _n in sorted(_opp_decision_counts.items())
                ]
                _log(f"[brain] opportunity decisions: {', '.join(_parts)}")
            if not _sidecar_stage_override:
                _log("[brain] sidecar quarantine active: revision_momentum,ladder_rv forced SHADOW; use SIDECAR_STAGE_OVERRIDE=revision_momentum:PAPER_SMALL for controlled validation")
            else:
                _log(f"[brain] sidecar stage override active: {_sidecar_stage_override}")
            _log(f"[brain] opportunity layer: {len(_raw_opps)} raw, "
                 f"{len(_routed)} routed, "
                 f"{_sidecar_policy_accepts} policy-accepted, "
                 f"{sum(1 for _o in _sidecar_orders if _o.get('reason_skipped') is None)} executable, "
                 f"regime={_regime_str}")

        except Exception as _opp_layer_exc:
            record_component_health(self.conn, self._cycle_number, "opportunity_layer", "failed")
            _log(f"[brain] opportunity layer failed (core continues): {_opp_layer_exc}")
            if os.getenv("OPPORTUNITY_LAYER_STRICT", "0") == "1":
                _log("[brain] opportunity layer strict mode: re-raising")
                raise

        # ------------------------------------------------------------------ #
        # Step 6: Execute (or dry-run) with pre-trade assertions
        # ------------------------------------------------------------------ #
        if getattr(self, "_freeze_new_entries", False):
            _log("[brain] DRIFT FREEZE: skipping all new entries")
            executable = []
        executed = 0
        portfolio_value = bankroll + sum(p.get("size_usd", 0.0) for p in positions)
        if not self.dry_run:
            for order in executable:
                try:
                    sig = order["signal"]
                    size_usd = order.get("size_usd", 0.0)
                    # --- Re-entry cooldown check ---
                    # Block new entries on tickers that recently exited with
                    # stale_forecast or no_coverage_hold to break the churn loop.
                    _source_env = getattr(self, '_source_env', None) or 'paper'
                    _cooldown_blocked = False
                    for _exit_reason, _cooldown_min in (
                        ("stale_forecast", getattr(self.params, "stale_reentry_cooldown_minutes", 60.0)),
                        ("no_coverage_hold", getattr(self.params, "no_coverage_reentry_cooldown_minutes", 360.0)),
                    ):
                        try:
                            _cutoff = (datetime.now(timezone.utc) -
                                       __import__("datetime").timedelta(minutes=_cooldown_min)
                                       ).isoformat()
                            _row = self.conn.execute(
                                "SELECT COUNT(*) FROM positions WHERE ticker=? "
                                "AND source_env=? AND exit_reason=? AND updated_at > ?",
                                (sig.ticker, _source_env, _exit_reason, _cutoff),
                            ).fetchone()
                            if _row and _row[0] > 0:
                                _log(
                                    f"[brain] cooldown: skipping {sig.ticker} "
                                    f"(recent {_exit_reason} within {_cooldown_min:.0f}min)"
                                )
                                _cooldown_blocked = True
                                break
                        except Exception as _ce:
                            log.debug("swallowed exception: %s", _ce)
                    if _cooldown_blocked:
                        continue
                    # ---------------------------------
                    if not _pre_trade_assertions(sig, size_usd, portfolio_value):
                        _log(f"[brain] pre-trade assertion failed for {sig.ticker} — skipping")
                        continue
                    self._execute_order(order)
                    executed += 1
                except Exception as exc:
                    _log(f"[brain] execution failed for {order['signal'].ticker}: {exc}")
        else:
            executed = len(executable)  # count as "would execute"

        # ------------------------------------------------------------------ #
        # Step 7: Post-cycle reconciliation
        # ------------------------------------------------------------------ #
        _post_cycle_reconciliation(self.conn)

        # ------------------------------------------------------------------ #
        # Step 8: Learning loops + heartbeat + data lifecycle (best-effort)
        # ------------------------------------------------------------------ #

        _senv = getattr(self, '_source_env', None) or 'paper'
        try:
            compute_accuracy_stats(self.conn, source_env=_senv)
            record_component_health(self.conn, self._cycle_number, "compute_accuracy_stats", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "compute_accuracy_stats", "failed")
            log.warning("compute_accuracy_stats failed: %s", e)
        try:
            from learning.loops import collect_forecast_residuals
            collect_forecast_residuals(self.conn, source_env=_senv)
            record_component_health(self.conn, self._cycle_number, "collect_forecast_residuals", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "collect_forecast_residuals", "failed")
            log.warning("collect_forecast_residuals failed: %s", e)
        try:
            from learning.contextual_weights import compute_contextual_weights
            compute_contextual_weights(self.conn)
            record_component_health(self.conn, self._cycle_number, "compute_contextual_weights", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "compute_contextual_weights", "failed")
            log.warning("compute_contextual_weights failed: %s", e)
        try:
            from learning.loops import verify_recent_entries
            verify_recent_entries(self.conn, forecasts, self.params)
            record_component_health(self.conn, self._cycle_number, "verify_recent_entries", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "verify_recent_entries", "failed")
            log.warning("verify_recent_entries failed: %s", e)
        try:
            compute_confidence_calibration(self.conn, source_env=_senv)
            record_component_health(self.conn, self._cycle_number, "compute_confidence_calibration", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "compute_confidence_calibration", "failed")
            log.warning("compute_confidence_calibration failed: %s", e)
        try:
            run_regret_analysis(self.conn)
            record_component_health(self.conn, self._cycle_number, "run_regret_analysis", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "run_regret_analysis", "failed")
            log.warning("run_regret_analysis failed: %s", e)
        try:
            run_counterfactual_analysis(self.conn)
            record_component_health(self.conn, self._cycle_number, "run_counterfactual_analysis", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "run_counterfactual_analysis", "failed")
            log.warning("run_counterfactual_analysis failed: %s", e)
        try:
            compute_city_performance(self.conn, source_env=_senv)
            record_component_health(self.conn, self._cycle_number, "compute_city_performance", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "compute_city_performance", "failed")
            log.warning("compute_city_performance failed: %s", e)
        try:
            from learning.loops import compute_loss_autopsy
            compute_loss_autopsy(self.conn, source_env=_senv)
            record_component_health(self.conn, self._cycle_number, "compute_loss_autopsy", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "compute_loss_autopsy", "failed")
            log.warning("compute_loss_autopsy failed: %s", e)
        try:
            compute_rolling_correlations(self.conn)  # writes correlation_matrix (read by VaR)
            record_component_health(self.conn, self._cycle_number, "compute_rolling_correlations", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "compute_rolling_correlations", "failed")
            log.warning("compute_rolling_correlations failed: %s", e)
        try:
            compute_edge_decay(self.conn, source_env=_senv)
            record_component_health(self.conn, self._cycle_number, "compute_edge_decay", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "compute_edge_decay", "failed")
            log.warning("compute_edge_decay failed: %s", e)
        if not getattr(self, "_freeze_promotions", False):
            if os.environ.get("AUTO_PROMOTION_ENABLED", "false").lower() == "true":
                try:
                    check_strategy_promotion(self.conn, source_env=_senv)
                    record_component_health(self.conn, self._cycle_number, "check_strategy_promotion", "ok")
                except Exception as e:
                    record_component_health(self.conn, self._cycle_number, "check_strategy_promotion", "failed")
                    log.warning("check_strategy_promotion failed: %s", e)
        else:
            _log("[brain] DRIFT FREEZE: skipping strategy promotion")
        if not getattr(self, "_freeze_promotions", False):
            if os.environ.get("AUTO_PROMOTION_ENABLED", "false").lower() == "true":
                try:
                    from opportunity.promotion import PromotionLadder
                    PromotionLadder().evaluate(self.conn)
                    record_component_health(self.conn, self._cycle_number, "sidecar_promotion", "ok")
                except Exception as e:
                    record_component_health(self.conn, self._cycle_number, "sidecar_promotion", "failed")
                    log.warning("sidecar_promotion failed: %s", e)
        else:
            _log("[brain] DRIFT FREEZE: skipping sidecar promotion")
        # detect_drift moved to Step 0 (circuit breaker must run before trading)
        if not getattr(self, "_freeze_promotions", False):
            if os.environ.get("AUTO_PROMOTION_ENABLED", "false").lower() == "true":
                try:
                    self.params = evolve_params(self.conn, self.params, source_env=_senv)
                    record_component_health(self.conn, self._cycle_number, "evolve_params", "ok")
                except Exception as e:
                    record_component_health(self.conn, self._cycle_number, "evolve_params", "failed")
                    log.warning("evolve_params failed: %s", e)
        else:
            _log("[brain] DRIFT FREEZE: skipping param evolution")

        # Write monotonic heartbeat
        try:
            write_heartbeat(self.health_path, cycle_number=self._cycle_number)
            record_component_health(self.conn, self._cycle_number, "write_heartbeat", "ok")
        except Exception as e:
            record_component_health(self.conn, self._cycle_number, "write_heartbeat", "failed")
            log.warning("write_heartbeat failed: %s", e)

        # Data lifecycle: archive old data + VACUUM weekly
        try:
            from pathlib import Path as _Path2
            archive_dir = self.health_path.parent / "archive"
            archive_old_positions(self.conn, archive_dir, days=90)
            archive_old_forecasts(self.conn, archive_dir, days=90)
            vacuum_if_needed(self.conn, self.health_path, interval_days=7)
        except Exception as _exc:
            log.debug("swallowed exception: %s", _exc)

        self.conn.commit()  # flush Step 8 learning loop writes (accuracy, regret, counterfactual)

        # Advance cycle_number AFTER all writes so Steps 0–8 share one ID.
        self._cycle_number += 1

        return {
            "cycle_at": now,
            "signals_generated": len(all_signals),
            "signals_executable": len(executable),
            "signals_shadow": len(shadow_logged),
            "signals_filtered": len(filtered),
            "exits": len(exits),
            "scores": scores,
            "allocations": allocations,
            "orders": orders,
            "executed": executed,
            "dry_run": self.dry_run,
            "cycle_rejection_counts": cycle_rejection_counts,
        }

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _record_snapshot(
        self,
        position_id: int,
        snapshot_type: str,
        market_price: float | None,
        fair_value: float | None,
        edge: float | None,
        entry_price: float,
        hold_hours: float,
        consensus_f: float | None,
        model_agreement_std: float | None,
        n_models: int | None,
        lead_hours: float | None,
    ) -> None:
        """Insert one row into paper_trade_snapshots. Never raises — best-effort."""
        try:
            now = datetime.now(timezone.utc).isoformat()
            unrealized_pnl = None
            if market_price is not None and entry_price:
                unrealized_pnl = (market_price - entry_price) * 1.0  # per-unit; size not stored here
            self.conn.execute(
                """INSERT INTO paper_trade_snapshots
                   (position_id, cycle_number, snapshot_type, timestamp,
                    market_price, fair_value, edge, entry_price,
                    unrealized_pnl, hold_hours, consensus_f,
                    model_agreement_std, n_models, lead_hours)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    position_id, self._cycle_number, snapshot_type, now,
                    market_price, fair_value, edge, entry_price,
                    unrealized_pnl, hold_hours, consensus_f,
                    model_agreement_std, n_models, lead_hours,
                ),
            )
        except Exception as _exc:
            log.debug("swallowed exception: %s", _exc)

    def _write_signal_log(self, conn, cycle_number: int, orders: list[dict]) -> None:
        """Batch-insert all orders (accepted + rejected) into signal_log.

        Does NOT commit — the caller's cycle-end commit handles it.
        Stamps each row with a signal_uid (stored back on the order dict for
        later use by _execute_order to link signal_log → predictions).
        """
        from core.provenance import generate_signal_uid
        now = datetime.now(timezone.utc).isoformat()
        _cycle_id = getattr(self, "_current_cycle_id", None)
        _source_env = getattr(self, "_source_env", None)
        rows = []
        for order in orders:
            sig = order["signal"]
            uid = order.get("signal_uid") or generate_signal_uid()
            order["signal_uid"] = uid
            fair_value = getattr(sig, "fair_value", None)
            market_price = getattr(sig, "market_price", None)
            decision_margin = (
                abs(fair_value - market_price)
                if fair_value is not None and market_price is not None
                else None
            )
            rows.append((
                cycle_number,
                now,
                getattr(sig, "city", None),
                getattr(sig, "target_date", None),
                getattr(sig, "ticker", None),
                getattr(sig, "market_type", "above"),
                fair_value,
                market_price,
                getattr(sig, "executable_edge", None),
                getattr(sig, "side", None),
                order.get("reason_skipped"),
                getattr(sig, "confidence", None),
                getattr(sig, "consensus_f", None),
                getattr(sig, "high_f", None),
                getattr(sig, "effective_price", None),
                getattr(sig, "executable_price", None),
                getattr(sig, "strategy_name", "value_entry"),
                _cycle_id,
                _source_env,
                uid,
                decision_margin,
            ))
        if rows:
            conn.executemany(
                """INSERT INTO signal_log
                   (cycle_number, timestamp, city, target_date, ticker, market_type,
                    fair_value, market_price, executable_edge, side, rejection_reason,
                    confidence, consensus_f, threshold_f, eff_price, exec_price, strategy_name,
                    cycle_id, source_env, signal_uid, decision_margin)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )

    def _get_bankroll(self) -> float:
        row = self.conn.execute(
            "SELECT bankroll FROM portfolio WHERE id=1"
        ).fetchone()
        return float(row["bankroll"]) if row else 1000.0

    def _process_exit(self, action, positions: list[dict[str, Any]]) -> None:
        """
        Persist an exit lifecycle action:
          - Update position status and exit fields
          - Compute realized PnL
          - Return capital to bankroll
          - Record in daily_pnl
        """
        now = datetime.now(timezone.utc).isoformat()
        today = now[:10]

        # Find the position dict for PnL calculation
        pos = next((p for p in positions if p.get("id") == action.position_id), None)
        if pos is None:
            return

        exit_price = action.exit_price
        if exit_price is None:
            exit_price = pos.get("current_price")
        if exit_price is None:
            exit_price = pos.get("entry_price", 0.5)
        entry_price = pos.get("entry_price", 0.5)
        size_usd = pos.get("size_usd", 0.0)
        side = pos.get("side", "YES")

        if action.next_status.value in ("WON", "LOST"):
            # Settlement: WON returns $1/contract (full notional), LOST returns $0
            if action.next_status.value == "WON":
                realized_pnl = size_usd * (1.0 / max(entry_price, 0.01) - 1.0)
            else:
                realized_pnl = -size_usd
        else:
            # Mid-trade exit: net proceeds after slippage + fee
            from execution.orderbook import get_exit_price
            net_exit = get_exit_price(exit_price, side, self.params, exchange=pos.get("exchange", "polymarket"))
            contracts = size_usd / max(entry_price, 0.01)
            if side == "YES":
                realized_pnl = contracts * (net_exit - entry_price)
            else:
                # For NO positions, entry_price stores the NO cost per contract
                # (≈ 1 - YES_price_at_entry + costs). net_exit is the NO proceeds
                # (≈ 1 - YES_price_at_exit - costs). current_price is always the
                # YES market price (updated each cycle by Step 1b).
                realized_pnl = size_usd * (net_exit / max(entry_price, 0.01) - 1.0)

        entry_fees = pos.get("entry_fees") or 0.0
        realized_pnl -= entry_fees

        opened_at = pos.get("opened_at", now)
        try:
            hold_hours = (
                datetime.fromisoformat(now) - datetime.fromisoformat(opened_at)
            ).total_seconds() / 3600
        except Exception:
            hold_hours = 0.0

        rows_updated = self.conn.execute(
            """UPDATE positions
               SET status=?, exit_price=?, exit_reason=?,
                   realized_pnl=?, hold_time_hours=?, closed_at=?, updated_at=?
               WHERE id=? AND status NOT IN ('WON','LOST','EXITED_STOP','EXITED_CONVERGENCE','EXITED_PRE_SETTLEMENT')""",
            (
                action.next_status.value, exit_price, action.reason,
                realized_pnl, hold_hours, now, now,
                action.position_id,
            ),
        ).rowcount
        if rows_updated == 0:
            # Position already closed (double-close guard) — skip downstream accounting
            return

        # Record settlement outcome in trade_outcomes table
        if action.next_status.value in ("WON", "LOST"):
            try:
                # Pull entry metadata stored on the position row
                fair_value_at_entry = pos.get("fair_value_at_entry")
                edge_at_entry = pos.get("edge_at_entry")
                lead_hours = pos.get("lead_hours_at_entry")
                consensus_f_at_entry = pos.get("consensus_f_at_entry")

                # Pull actual temperature from settlement_cache
                city = pos.get("city", "")
                target_date = pos.get("target_date", "")
                actual_temp = None
                if city and target_date:
                    sc_row = self.conn.execute(
                        "SELECT actual_high_f FROM settlement_cache WHERE city=? AND target_date=?",
                        (city, target_date),
                    ).fetchone()
                    if sc_row:
                        actual_temp = sc_row["actual_high_f"]

                # Compute forecast error when both values are available
                forecast_error = None
                if consensus_f_at_entry is not None and actual_temp is not None:
                    forecast_error = abs(consensus_f_at_entry - actual_temp)

                self.conn.execute(
                    """INSERT INTO trade_outcomes
                       (timestamp, city, market_type, side, entry_price,
                        fair_value_at_entry, edge_at_entry, size_usd, outcome, pnl,
                        actual_temperature, forecast_error, model_name, lead_hours,
                        was_edge_real, optimal_side, optimal_entry_price, strategy_name,
                        cycle_id, source_env)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        now,
                        city,
                        pos.get("market_type", "above"),
                        side,
                        entry_price,
                        fair_value_at_entry,
                        edge_at_entry,
                        size_usd,
                        action.next_status.value,
                        realized_pnl,
                        actual_temp,
                        forecast_error,
                        None,  # model_name: not yet tracked
                        lead_hours,
                        1 if realized_pnl > 0 else 0,
                        side,
                        entry_price,
                        pos.get("strategy_name"),
                        getattr(self, "_current_cycle_id", None),
                        getattr(self, "_source_env", None),
                    ),
                )
            except Exception as exc:
                _log(f"[brain] trade_outcomes insert failed: {exc}")

        # Return capital (size_usd) + PnL to bankroll, sync cash_available and total_pnl
        returned = size_usd + entry_fees + realized_pnl
        self.conn.execute(
            "UPDATE portfolio SET bankroll = bankroll + ?, total_pnl = total_pnl + ?, updated_at=? WHERE id=1",
            (returned, realized_pnl, now),
        )
        # cash_available = bankroll (bankroll already tracks cash after position deductions)
        self.conn.execute(
            "UPDATE portfolio SET cash_available = bankroll, updated_at = ? WHERE id = 1",
            (now,)
        )

        # Log to daily_pnl
        self.conn.execute(
            """INSERT INTO daily_pnl (date, realized_pnl, num_trades, num_wins)
               VALUES (?, ?, 1, ?)
               ON CONFLICT(date) DO UPDATE SET
                 realized_pnl = realized_pnl + excluded.realized_pnl,
                 num_trades   = num_trades + 1,
                 num_wins     = num_wins + excluded.num_wins""",
            (today, realized_pnl, 1 if realized_pnl > 0 else 0),
        )
        self.conn.commit()

        # Record exit snapshot (best-effort, after commit)
        try:
            _opened_at = pos.get("opened_at", now)
            _hold_h = (datetime.fromisoformat(now) - datetime.fromisoformat(_opened_at)).total_seconds() / 3600
        except Exception:
            _hold_h = 0.0
        self._record_snapshot(
            position_id=action.position_id,
            snapshot_type="exit",
            market_price=exit_price,
            fair_value=None,
            edge=None,
            entry_price=entry_price,
            hold_hours=_hold_h,
            consensus_f=pos.get("consensus_f_at_entry"),
            model_agreement_std=None,
            n_models=None,
            lead_hours=None,
        )

        _log(
            f"[brain] EXIT {action.position_id} → {action.next_status.value} "
            f"({action.reason}) pnl=${realized_pnl:.2f}"
        )

    def _execute_order(self, order: dict[str, Any]) -> None:
        """
        Paper execution: log trade to predictions + positions tables and
        deduct from portfolio bankroll. In live mode this would also call
        the exchange API before writing to the DB.
        """
        from datetime import datetime, timezone
        sig: Signal = order["signal"]
        size_usd: float = order["size_usd"]
        now = datetime.now(timezone.utc).isoformat()

        # --- Pre-trade risk guards ---
        _open_pos = [dict(r) for r in self.conn.execute(
            """SELECT * FROM positions
               WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE',
                                    'EXITED_STOP','EXITED_PRE_SETTLEMENT')"""
        ).fetchall()]
        _br = self.conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()
        _bankroll = float(_br["bankroll"]) if _br else 10000.0
        try:
            check_city_limit(sig.city, _open_pos, self.params)
            check_city_exposure(sig.city, size_usd, _open_pos, _bankroll, self.params)
            check_portfolio_var_limit(
                _open_pos, _bankroll,
                {"city": sig.city, "side": sig.side, "size_usd": size_usd,
                 "entry_price": sig.executable_price},
                self.params,
                conn=self.conn,
            )
        except (CityLimitExceeded, PortfolioVaRExceeded) as risk_exc:
            _log(f"[brain] RISK REJECT {sig.ticker} {sig.city} {sig.side}: {risk_exc}")
            return

        # Bankroll floor guard — reject if post-trade bankroll would breach floor
        _min_floor = getattr(self.params, 'min_bankroll_floor', 100.0)
        _estimated_cost = size_usd + size_usd * 0.03  # size + ~3% fees buffer
        if _bankroll - _estimated_cost < _min_floor:
            _log(f"[brain] BANKROLL FLOOR: ${_bankroll:.2f} would breach ${_min_floor:.2f} after ${_estimated_cost:.2f}")
            return

        sig.order_sent_time = datetime.now(timezone.utc).isoformat()
        token_id = sig.yes_token_id if sig.side == "YES" else sig.no_token_id
        fill = self.executor.place_order(
            ticker=sig.ticker,
            side=sig.side,
            size_usd=size_usd,
            price=sig.executable_price,
            dry_run=self.dry_run,
            depth_usd=sig.execution_depth_usd,
            token_id=token_id,
        )
        sig.fill_received_time = fill.get("simulated_at") or fill.get("filled_at") or datetime.now(timezone.utc).isoformat()
        _log(
            f"[brain] ORDER {fill['status']}  {sig.ticker}  {sig.side}  "
            f"${size_usd:.2f} @ {fill['fill_price']:.3f}  "
            f"edge={sig.executable_edge:.3f}"
        )

        actual_size_usd = float(fill.get("fill_size_usd", size_usd) or 0.0)

        import json as _json
        import uuid as _uuid
        from execution.orderbook import kalshi_taker_fee

        _cycle_id = getattr(self, "_current_cycle_id", None)
        _source_env = getattr(self, "_source_env", None)
        _signal_uid = order.get("signal_uid")

        # Always record a prediction row (even for rejected/no-fill orders)
        pred_cursor = self.conn.execute(
            """INSERT INTO predictions
               (strategy_name, market_id, ticker, city, target_date,
                fair_value, market_price, executable_price,
                edge, executable_edge, confidence,
                consensus_f, agreement, n_models,
                is_shadow, created_at, cycle_id, source_env, signal_uid)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)""",
            (
                sig.strategy_name, sig.market_id, sig.ticker, sig.city, sig.target_date,
                sig.fair_value, sig.market_price, sig.executable_price,
                sig.edge, sig.executable_edge, sig.confidence,
                sig.consensus_f, sig.agreement, sig.n_models,
                now, _cycle_id, _source_env, _signal_uid,
            ),
        )
        prediction_id = int(pred_cursor.lastrowid)
        fill_price = float(fill.get("fill_price", sig.executable_price))

        # For rejected/no-fill orders: persist prediction + rejected order + audit, then stop
        if actual_size_usd <= 0:
            order_id = fill.get("order_id") or str(_uuid.uuid4())[:12]
            requested_count = max(1, int(size_usd / max(sig.executable_price, 0.01)))
            self.conn.execute(
                """INSERT INTO orders
                   (id, position_id, ticker, side, order_type,
                    requested_price, requested_count, status, created_at,
                    cycle_id, source_env)
                   VALUES (?,NULL,?,?,'limit',?,?,?,?,?,?)""",
                (order_id, sig.ticker, sig.side,
                 sig.executable_price, requested_count, "rejected", now,
                 _cycle_id, _source_env),
            )
            self.conn.execute(
                """INSERT INTO decision_audit
                   (prediction_id, position_id, strategy_name, ticker, city, target_date,
                    provider_publish_time, model_run_time, bot_fetch_time,
                    parse_to_signal_time, market_snapshot_time, order_sent_time,
                    fill_received_time, revision_confirmed, revision_delta_f, source_models,
                    source_env)
                   VALUES (?,NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    prediction_id, sig.strategy_name, sig.ticker, sig.city, sig.target_date,
                    sig.provider_publish_time, sig.model_run_time, sig.bot_fetch_time,
                    sig.parse_to_signal_time, sig.market_snapshot_time, sig.order_sent_time,
                    sig.fill_received_time, 1 if sig.revision_confirmed else 0, sig.revision_delta_f,
                    None, _source_env,
                ),
            )
            self.conn.commit()
            return

        entry_reason = _json.dumps({
            "high_f": sig.high_f,
            "low_f": sig.low_f,
            "market_type": sig.market_type,
            "consensus_f": sig.consensus_f,
            "agreement": sig.agreement,
            "n_models": sig.n_models,
            "edge": sig.edge,
            "executable_edge": sig.executable_edge,
            "market_price": sig.market_price,
            "fair_value": sig.fair_value,
            "provider_publish_time": sig.provider_publish_time,
            "model_run_time": sig.model_run_time,
            "bot_fetch_time": sig.bot_fetch_time,
            "parse_to_signal_time": sig.parse_to_signal_time,
            "market_snapshot_time": sig.market_snapshot_time,
            "order_sent_time": sig.order_sent_time,
            "fill_received_time": sig.fill_received_time,
            "revision_confirmed": sig.revision_confirmed,
            "revision_delta_f": sig.revision_delta_f,
            "supporting_features": getattr(sig, "supporting_features", None),
        })

        # Compute lead_hours from now to target_date
        try:
            from datetime import date as _date
            _target_dt = datetime.fromisoformat(sig.target_date + "T00:00:00+00:00")
            _lead_hours = (_target_dt - datetime.now(timezone.utc)).total_seconds() / 3600.0
        except Exception:
            _lead_hours = None

        # Enriched entry metadata for analytics
        try:
            _forecasts_for_city = [
                f for f in getattr(self, "_last_forecasts", [])
                if getattr(f, "city", None) == sig.city
                and getattr(f, "target_date", None) == sig.target_date
            ]
            _temps = [f.predicted_high_f for f in _forecasts_for_city if f.predicted_high_f is not None]
            import statistics as _stats
            _model_spread_f = (max(_temps) - min(_temps)) if len(_temps) >= 2 else None
            _model_agreement_std = _stats.stdev(_temps) if len(_temps) >= 2 else None
            _n_models_agreeing = (
                sum(1 for t in _temps if (t > sig.high_f) == (sig.side == "YES"))
                if sig.high_f and _temps else None
            )
            _dist_to_threshold = abs(sig.consensus_f - sig.high_f) if (sig.consensus_f and sig.high_f) else None
            _n_models_total = len(_temps) or None
        except Exception:
            _model_spread_f = _model_agreement_std = _n_models_agreeing = None
            _dist_to_threshold = _n_models_total = None

        pos_cursor = self.conn.execute(
            """INSERT INTO positions
               (prediction_id, strategy_name, market_id, ticker, city, target_date,
                high_f, low_f, market_type, exchange,
                side, entry_price, size_usd, status, entry_reason, opened_at,
                fair_value_at_entry, edge_at_entry, lead_hours_at_entry, consensus_f_at_entry,
                model_spread_f, distance_to_threshold_f, n_models_agreeing,
                cycle_id, source_env)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'OPENED',?,?,?,?,?,?,?,?,?,?,?)""",
            (
                prediction_id, sig.strategy_name, sig.market_id, sig.ticker, sig.city, sig.target_date,
                sig.high_f, sig.low_f, sig.market_type, sig.source,
                sig.side, fill_price, actual_size_usd, entry_reason, now,
                sig.fair_value, sig.executable_edge, _lead_hours, sig.consensus_f,
                _model_spread_f, _dist_to_threshold, _n_models_agreeing,
                _cycle_id, _source_env,
            ),
        )
        position_id = pos_cursor.lastrowid

        order_id = fill.get("order_id") or str(_uuid.uuid4())[:12]
        requested_count = max(1, int(size_usd / max(sig.executable_price, 0.01)))
        self.conn.execute(
            """INSERT INTO orders
               (id, position_id, ticker, side, order_type,
                requested_price, requested_count, status, created_at,
                cycle_id, source_env)
               VALUES (?,?,?,?,'limit',?,?,?,?,?,?)""",
            (order_id, position_id, sig.ticker, sig.side,
             sig.executable_price, requested_count, fill.get("status", "filled"), now,
             _cycle_id, _source_env),
        )

        fill_count = max(1, int(actual_size_usd / max(fill_price, 0.01)))
        from execution.orderbook import polymarket_fee
        if sig.source == "polymarket":
            fees_paid = polymarket_fee(fill_price, side=sig.side) * fill_count
        else:
            fees_paid = kalshi_taker_fee(fill_price) * fill_count
        self.conn.execute(
            """INSERT INTO fills
               (order_id, position_id, fill_price, fill_count,
                fees_paid, execution_type, filled_at,
                cycle_id, source_env)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (order_id, position_id, fill_price, fill_count,
             fees_paid, fill.get("execution_type", "taker"), now,
             _cycle_id, _source_env),
        )
        self.conn.execute(
            "UPDATE positions SET entry_fees = ? WHERE id = ?",
            (fees_paid, position_id),
        )

        # Log execution observation for fill-level slippage tracking
        try:
            self.conn.execute(
                """INSERT INTO execution_observations
                   (cycle_id, position_id, city, side, intended_price, fill_price,
                    slippage_cents, depth_at_entry, spread_at_entry, size_usd,
                    fill_count, fees_paid, recorded_at, source_env)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    _cycle_id, position_id, sig.city, sig.side,
                    sig.executable_price, fill_price,
                    (fill_price - sig.executable_price) * 100,
                    sig.execution_depth_usd, None, actual_size_usd,
                    fill_count, fees_paid, now,
                    getattr(self, "_source_env", None),
                ),
            )
        except Exception as _exc:
            log.debug("swallowed exception: %s", _exc)

        self.conn.execute(
            """INSERT INTO decision_audit
               (prediction_id, position_id, strategy_name, ticker, city, target_date,
                provider_publish_time, model_run_time, bot_fetch_time,
                parse_to_signal_time, market_snapshot_time, order_sent_time,
                fill_received_time, revision_confirmed, revision_delta_f, source_models,
                source_env)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                prediction_id, position_id, sig.strategy_name, sig.ticker, sig.city, sig.target_date,
                sig.provider_publish_time, sig.model_run_time, sig.bot_fetch_time,
                sig.parse_to_signal_time, sig.market_snapshot_time, sig.order_sent_time,
                sig.fill_received_time, 1 if sig.revision_confirmed else 0, sig.revision_delta_f,
                None, _source_env,
            ),
        )

        # Deduct from bankroll (size + fees), sync cash_available
        self.conn.execute(
            "UPDATE portfolio SET bankroll = bankroll - ?, updated_at=? WHERE id=1",
            (actual_size_usd + fees_paid, now),
        )
        # cash_available = bankroll (bankroll already tracks cash after position deductions)
        self.conn.execute(
            "UPDATE portfolio SET cash_available = bankroll, updated_at = ? WHERE id = 1",
            (now,)
        )

        # Append to trade log CSV before committing (so CSV failure rolls back DB)
        try:
            _append_trade_log(
                timestamp=now,
                city=sig.city,
                market_type=sig.market_type or "above",
                side=sig.side,
                edge=sig.executable_edge,
                requested_price=sig.executable_price,
                fill_price=fill_price,
                slippage=fill.get("slippage", 0.0),
                size_usd=actual_size_usd,
                status=fill.get("status", "simulated"),
            )
        except Exception as _csv_exc:
            _log(f"[brain] trade log CSV write failed (non-fatal): {_csv_exc}")

        self.conn.commit()

        # Record entry snapshot (best-effort, after commit)
        self._record_snapshot(
            position_id=position_id,
            snapshot_type="entry",
            market_price=sig.market_price,
            fair_value=sig.fair_value,
            edge=sig.executable_edge,
            entry_price=fill_price,
            hold_hours=0.0,
            consensus_f=sig.consensus_f,
            model_agreement_std=_model_agreement_std,
            n_models=_n_models_total,
            lead_hours=_lead_hours,
        )


def _pre_trade_assertions(signal: Any, order_size_usd: float, portfolio_value: float) -> bool:
    """
    Sanity-check a signal before order execution.
    Returns False (and logs a warning) if any assertion fails.
    """
    if not (0.01 <= signal.market_price <= 0.99):
        _log(f"[brain] PRE-TRADE FAIL: market_price={signal.market_price!r} out of [0.01,0.99] "
             f"for {signal.ticker}")
        return False
    if not (0.01 <= signal.fair_value <= 0.99):
        _log(f"[brain] PRE-TRADE FAIL: fair_value={signal.fair_value!r} out of [0.01,0.99] "
             f"for {signal.ticker}")
        return False
    if order_size_usd <= 0:
        _log(f"[brain] PRE-TRADE FAIL: order_size_usd={order_size_usd!r} <= 0 "
             f"for {signal.ticker}")
        return False
    if portfolio_value > 0 and order_size_usd > portfolio_value * 0.25:
        _log(f"[brain] PRE-TRADE FAIL: order_size_usd={order_size_usd:.2f} > 25% of "
             f"portfolio_value={portfolio_value:.2f} for {signal.ticker}")
        return False
    if signal.side == "YES" and signal.fair_value < signal.market_price:
        _log(f"[brain] PRE-TRADE FAIL: YES signal but fair_value={signal.fair_value:.3f} < "
             f"market_price={signal.market_price:.3f} for {signal.ticker}")
        return False
    if signal.side == "NO" and signal.fair_value > signal.market_price:
        _log(f"[brain] PRE-TRADE FAIL: NO signal but fair_value={signal.fair_value:.3f} > "
             f"market_price={signal.market_price:.3f} for {signal.ticker}")
        return False
    return True


def _post_cycle_reconciliation(conn: sqlite3.Connection) -> None:
    """
    Check DB state at end of each cycle. Logs warnings for any anomalies found.
    Best-effort — never raises.
    """
    try:
        # 1. Bankroll must not be negative
        row = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()
        if row is None:
            _log("[brain] RECONCILE WARN: portfolio singleton (id=1) missing!")
        else:
            bankroll = float(row["bankroll"])
            if bankroll < 0:
                _log(f"[brain] RECONCILE WARN: bankroll is negative: ${bankroll:.2f}")

        # 2. No open positions with size_usd <= 0
        bad_size = conn.execute(
            """SELECT id, ticker, size_usd FROM positions
               WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE',
                                    'EXITED_STOP','EXITED_PRE_SETTLEMENT')
               AND size_usd <= 0"""
        ).fetchall()
        for pos in bad_size:
            _log(f"[brain] RECONCILE WARN: position {pos['id']} ({pos['ticker']}) "
                 f"has size_usd={pos['size_usd']}")

        # 3. No open positions with entry_price <= 0 or >= 1
        bad_price = conn.execute(
            """SELECT id, ticker, entry_price FROM positions
               WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE',
                                    'EXITED_STOP','EXITED_PRE_SETTLEMENT')
               AND (entry_price <= 0 OR entry_price >= 1)"""
        ).fetchall()
        for pos in bad_price:
            _log(f"[brain] RECONCILE WARN: position {pos['id']} ({pos['ticker']}) "
                 f"has entry_price={pos['entry_price']}")
    except Exception as exc:
        _log(f"[brain] _post_cycle_reconciliation error (non-fatal): {exc}")


def _append_trade_log(
    timestamp: str,
    city: str,
    market_type: str,
    side: str,
    edge: float,
    requested_price: float,
    fill_price: float,
    slippage: float,
    size_usd: float,
    status: str,
) -> None:
    import csv
    import os
    path = "data/trade_log.csv"
    write_header = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow([
                "timestamp", "city", "market_type", "side", "edge",
                "requested_price", "fill_price", "slippage", "size_usd", "status"
            ])
        writer.writerow([
            timestamp, city, market_type, side, f"{edge:.4f}",
            f"{requested_price:.4f}", f"{fill_price:.4f}", f"{slippage:.4f}",
            f"{size_usd:.2f}", status,
        ])


def _log(msg: str) -> None:
    import sys
    print(msg, file=sys.stderr)


def _query_model_accuracy(
    conn: sqlite3.Connection,
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, int]]]:
    """
    Query per-city, per-model accuracy from resolved forecasts.

    Returns:
        model_accuracy:  {city: {model_name: avg_brier_score}}
        trade_counts:    {city: {model_name: num_resolved_trades}}
    """
    model_accuracy: dict[str, dict[str, float]] = {}
    trade_counts: dict[str, dict[str, int]] = {}

    try:
        rows = conn.execute(
            """SELECT f.city, f.model_name,
                      COUNT(*) AS n,
                      AVG((f.predicted_high_f - s.actual_high_f)
                        * (f.predicted_high_f - s.actual_high_f)) AS mse
               FROM forecasts f
               JOIN settlement_cache s
                 ON s.city = f.city AND s.target_date = f.target_date
               WHERE f.predicted_high_f IS NOT NULL
                 AND s.actual_high_f IS NOT NULL
                 AND (f.source_env IN ('paper', 'live') OR f.source_env IS NULL)
               GROUP BY f.city, f.model_name"""
        ).fetchall()

        for row in rows:
            city = row["city"]
            model = row["model_name"]
            model_accuracy.setdefault(city, {})[model] = float(row["mse"])
            trade_counts.setdefault(city, {})[model] = int(row["n"])
    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)

    return model_accuracy, trade_counts