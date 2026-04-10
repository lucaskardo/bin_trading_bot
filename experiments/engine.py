"""
Experiment platform — Frontier Evaluator Engine (Phase 2).

Replays select_signals() from a frozen FrontierSnapshot with variant Params,
then compares each variant decision against the observed official baseline
using a stable composite match_key.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from experiments.types import (
    FrontierSnapshot,
    ExperimentVariant,
    ExperimentRun,
    _dumps,
)
from experiments.storage import (
    save_run,
    save_variant_result,
    save_decision,
    update_run_status,
)
from shared.params import Params
from strategies.base import Signal
from strategy_router.selector import select_signals

_SIGNAL_FIELDS = set(Signal.__dataclass_fields__)


def _reconstruct_signals(signal_dicts: list[dict]) -> list[Signal]:
    """Rebuild Signal objects, filtering out unknown keys."""
    signals = []
    for d in signal_dicts:
        known = {k: v for k, v in d.items() if k in _SIGNAL_FIELDS}
        signals.append(Signal(**known))
    return signals


def _build_variant_params(overrides: dict) -> Params:
    """Start from Params() defaults and apply overrides via dataclasses.replace."""
    return replace(Params(), **overrides)


def _match_key(sig: Any) -> str:
    """Stable composite key: ticker | strategy_name | side."""
    ticker = sig.ticker if hasattr(sig, "ticker") else sig.get("ticker", "")
    name = sig.strategy_name if hasattr(sig, "strategy_name") else sig.get("strategy_name", "")
    side = sig.side if hasattr(sig, "side") else sig.get("side", "")
    return f"{ticker}|{name}|{side}"


def _classify_delta(v_accepted: bool, o_accepted: bool,
                    v_reason: str | None, o_reason: str | None,
                    v_size: float, o_size: float) -> str:
    if v_accepted and o_accepted:
        if abs(v_size - o_size) / max(o_size, 1.0) > 0.10:
            return "different_size"
        return "same"
    if not v_accepted and not o_accepted:
        if v_reason == o_reason:
            return "same"
        return "different_reason"
    if v_accepted and not o_accepted:
        return "variant_accepts_official_rejects"
    return "variant_rejects_official_accepts"


class FrontierEvaluator:
    def __init__(self, experiment_conn):
        self.conn = experiment_conn

    def evaluate_variant(self, snapshot: FrontierSnapshot, variant: ExperimentVariant) -> dict:
        """Replay select_signals with variant params; compare against official baseline."""
        signals = _reconstruct_signals(snapshot.signals)
        variant_params = _build_variant_params(variant.params_overrides)

        # Replay selection
        orders = select_signals(
            signals,
            snapshot.allocations,
            snapshot.open_positions,
            snapshot.bankroll,
            variant_params,
            paper_mode=True,
            component_health=snapshot.component_health or {},
            degradation_multiplier=snapshot.degradation_multiplier,
        )

        # Build official decisions lookup by match_key
        official_lookup: dict[str, dict] = {}
        for o in snapshot.official_orders:
            sig_dict = o.get("signal", {})
            key = f"{sig_dict.get('ticker', '')}|{sig_dict.get('strategy_name', '')}|{sig_dict.get('side', '')}"
            official_lookup[key] = o

        now = datetime.now(timezone.utc).isoformat()
        decisions = []
        accepted = 0
        rejected = 0
        total_edge = 0.0
        total_size = 0.0
        rejection_breakdown: dict[str, int] = {}

        for order in orders:
            sig = order["signal"]
            key = _match_key(sig)
            v_accepted = order.get("reason_skipped") is None
            v_reason = order.get("reason_skipped")
            v_size = order.get("size_usd", 0.0)

            official = official_lookup.get(key, {})
            o_accepted = official.get("reason_skipped") is None
            o_reason = official.get("reason_skipped")
            o_size = official.get("size_usd", 0.0)

            delta = _classify_delta(v_accepted, o_accepted, v_reason, o_reason, v_size, o_size)

            if v_accepted:
                accepted += 1
                total_edge += sig.executable_edge
                total_size += v_size
            else:
                rejected += 1
                rejection_breakdown[v_reason] = rejection_breakdown.get(v_reason, 0) + 1

            decisions.append({
                "snapshot_id": snapshot.snapshot_id,
                "match_key": key,
                "ticker": sig.ticker,
                "city": sig.city,
                "target_date": sig.target_date,
                "strategy_name": sig.strategy_name,
                "side": sig.side,
                "market_type": sig.market_type,
                "high_f": sig.high_f,
                "low_f": sig.low_f,
                "fair_value": sig.fair_value,
                "market_price": sig.market_price,
                "edge": sig.edge,
                "executable_edge": sig.executable_edge,
                "executable_price": sig.executable_price,
                "confidence": sig.confidence,
                "decision": "ACCEPT" if v_accepted else "REJECT",
                "reason": v_reason,
                "size_usd": v_size,
                "official_decision": "ACCEPT" if o_accepted else "REJECT",
                "official_reason": o_reason,
                "official_size_usd": o_size,
                "delta_vs_official": delta,
                "created_at": now,
            })

        return {
            "signals_evaluated": len(orders),
            "trades_accepted": accepted,
            "trades_rejected": rejected,
            "total_edge": total_edge,
            "avg_edge": total_edge / max(accepted, 1),
            "total_size_usd": total_size,
            "rejection_breakdown": rejection_breakdown,
            "decisions": decisions,
        }

    def run(self, snapshot: FrontierSnapshot, variants: list[ExperimentVariant],
            run_name: str = "") -> dict:
        """Evaluate all variants and persist results. Returns {variant_name: result_dict}."""
        run_id = uuid.uuid4().hex[:16]
        now = datetime.now(timezone.utc).isoformat()

        exp_run = ExperimentRun(
            run_id=run_id,
            snapshot_id=snapshot.snapshot_id,
            name=run_name or f"run_{run_id}",
            variants=variants,
            status="running",
            trust_level="research",
            created_at=now,
        )
        save_run(self.conn, exp_run)
        self.conn.commit()

        results = {}
        any_failed = False

        for variant in variants:
            # Get variant DB id for FK linkage
            variant_row = self.conn.execute(
                "SELECT id FROM experiment_variants WHERE run_id=? AND name=?",
                (run_id, variant.name),
            ).fetchone()
            variant_id = variant_row["id"] if variant_row else None

            try:
                result = self.evaluate_variant(snapshot, variant)
            except Exception as exc:
                any_failed = True
                results[variant.name] = {"error": str(exc), "status": "failed"}
                continue

            result_row = {
                "variant_id": variant_id,
                "run_id": run_id,
                "snapshot_id": snapshot.snapshot_id,
                "signals_evaluated": result["signals_evaluated"],
                "trades_accepted": result["trades_accepted"],
                "trades_rejected": result["trades_rejected"],
                "total_edge": result["total_edge"],
                "avg_edge": result["avg_edge"],
                "total_size_usd": result["total_size_usd"],
                "rejection_breakdown_json": _dumps(result["rejection_breakdown"]),
                "params_hash": _build_variant_params(variant.params_overrides).__class__.__name__,
                "created_at": now,
            }
            save_variant_result(self.conn, result_row)

            for dec in result["decisions"]:
                dec_row = dict(dec)
                dec_row["variant_id"] = str(variant_id) if variant_id else "__variant__"
                dec_row["run_id"] = run_id
                save_decision(self.conn, dec_row)

            self.conn.commit()
            results[variant.name] = result

        final_status = "failed" if any_failed and not results else "completed"
        update_run_status(self.conn, run_id, final_status)
        self.conn.commit()
        return results

    def compare(self, run_id: str) -> dict:
        """Aggregate deltas across all variants in a run."""
        rows = self.conn.execute(
            "SELECT variant_id, delta_vs_official, COUNT(*) as cnt "
            "FROM experiment_decisions WHERE run_id=? "
            "GROUP BY variant_id, delta_vs_official",
            (run_id,),
        ).fetchall()
        comparison: dict[str, dict[str, int]] = {}
        for row in rows:
            vid = str(row["variant_id"])
            comparison.setdefault(vid, {})[row["delta_vs_official"]] = row["cnt"]
        return comparison
