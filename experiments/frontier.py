"""
Experiment platform — Decision Frontier (Phase 3).

Records official decisions from a FrontierSnapshot and settles them
against actual outcomes from the official settlement_cache (read-only).
ALL writes go to experiment DB only.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from experiments.types import FrontierSnapshot


def record_frontier_decisions(
    experiment_conn: sqlite3.Connection,
    snapshot: FrontierSnapshot,
) -> None:
    """Insert official decisions from a snapshot into experiment_decisions."""
    now = datetime.now(timezone.utc).isoformat()
    for order in snapshot.official_orders:
        sig = order.get("signal", {})
        if not sig:
            continue
        decision = "ACCEPT" if order.get("reason_skipped") is None else "REJECT"
        match_key = f"{sig.get('ticker', '')}|{sig.get('strategy_name', '')}|{sig.get('side', '')}"
        experiment_conn.execute(
            """
            INSERT INTO experiment_decisions
              (variant_id, run_id, snapshot_id, match_key, ticker, city, target_date,
               strategy_name, side, market_type, high_f, low_f,
               fair_value, market_price, edge, executable_edge, executable_price,
               confidence, decision, reason, size_usd, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "__official__",
                "__official__",
                snapshot.snapshot_id,
                match_key,
                sig.get("ticker"),
                sig.get("city"),
                sig.get("target_date"),
                sig.get("strategy_name"),
                sig.get("side"),
                sig.get("market_type"),
                sig.get("high_f"),
                sig.get("low_f"),
                sig.get("fair_value"),
                sig.get("market_price"),
                sig.get("edge"),
                sig.get("executable_edge"),
                sig.get("executable_price"),
                sig.get("confidence"),
                decision,
                order.get("reason_skipped"),
                order.get("size_usd", 0.0),
                now,
            ),
        )


def settle_frontier_decisions(
    experiment_conn: sqlite3.Connection,
    official_conn: sqlite3.Connection,
) -> int:
    """Settle unsettled decisions against settlement_cache (official_conn is READ-ONLY).

    Returns count of newly settled rows.
    """
    # Read unsettled rows from experiment DB
    unsettled = experiment_conn.execute(
        "SELECT id, ticker, city, target_date, market_type, high_f, low_f, "
        "executable_price, size_usd, decision, side "
        "FROM experiment_decisions WHERE classification IS NULL"
    ).fetchall()

    settled_count = 0
    now = datetime.now(timezone.utc).isoformat()

    for row in unsettled:
        city = row["city"]
        target_date = row["target_date"]
        if not city or not target_date:
            continue

        # Read settlement from official DB (READ-ONLY query)
        sc = official_conn.execute(
            "SELECT actual_high_f FROM settlement_cache WHERE city=? AND target_date=?",
            (city, target_date),
        ).fetchone()

        if sc is None or sc["actual_high_f"] is None:
            continue  # not yet settled — skip

        actual = float(sc["actual_high_f"])
        market_type = (row["market_type"] or "above").lower()
        high_f = row["high_f"]
        low_f = row["low_f"]

        # Determine if YES side wins
        if market_type == "above":
            yes_won = actual >= high_f if high_f is not None else False
        elif market_type == "below":
            yes_won = actual <= high_f if high_f is not None else False
        elif market_type == "band":
            yes_won = (low_f is not None and high_f is not None
                       and low_f <= actual <= high_f)
        else:
            continue

        side = (row["side"] or "YES").upper()
        would_have_won = yes_won if side == "YES" else not yes_won

        # PnL calculation — executable_price is already side-aware
        entry_price = max(float(row["executable_price"] or 0.5), 0.01)
        decision = row["decision"]

        if decision == "ACCEPT":
            size = float(row["size_usd"] or 0.0)
            if would_have_won:
                raw_pnl = size * (1.0 / entry_price - 1.0)
                # Cap per-trade PnL to prevent cheap-bucket distortion
                pnl = min(raw_pnl, max(size * 3.0, 200.0))
                classification = "TRUE_ACCEPT"
            else:
                raw_pnl = -size
                # Floor per-trade loss
                pnl = max(raw_pnl, min(-size, -200.0))
                classification = "FALSE_ACCEPT"
        else:
            # REJECT: use hypothetical $50 size for opportunity cost tracking
            size = 50.0
            if would_have_won:
                pnl = size * (1.0 / entry_price - 1.0)
                classification = "FALSE_REJECT"
            else:
                pnl = -size
                classification = "TRUE_REJECT"

        experiment_conn.execute(
            "UPDATE experiment_decisions "
            "SET actual_high_f=?, would_have_pnl=?, classification=?, settled_at=?, outcome=? "
            "WHERE id=?",
            (actual, pnl, classification, now, 1 if would_have_won else 0, row["id"]),
        )
        settled_count += 1

    experiment_conn.commit()
    return settled_count


def compute_frontier_stats(experiment_conn: sqlite3.Connection) -> dict[str, Any]:
    """Aggregate frontier stats by rejection reason."""
    rows = experiment_conn.execute(
        """
        SELECT reason, decision, classification, would_have_pnl, COUNT(*) as cnt
        FROM experiment_decisions
        WHERE classification IS NOT NULL
        GROUP BY reason, decision, classification
        """
    ).fetchall()

    stats: dict[str, Any] = {}
    for row in rows:
        key = row["reason"] or "__accepted__"
        s = stats.setdefault(key, {
            "false_reject_count": 0,
            "true_reject_count": 0,
            "false_accept_count": 0,
            "true_accept_count": 0,
            "opportunity_cost": 0.0,
            "value_saved": 0.0,
            "sample_size": 0,
        })
        s["sample_size"] += row["cnt"]
        cls = row["classification"]
        if cls == "FALSE_REJECT":
            s["false_reject_count"] += row["cnt"]
            s["opportunity_cost"] += (row["would_have_pnl"] or 0.0) * row["cnt"]
        elif cls == "TRUE_REJECT":
            s["true_reject_count"] += row["cnt"]
            s["value_saved"] += abs(row["would_have_pnl"] or 0.0) * row["cnt"]
        elif cls == "FALSE_ACCEPT":
            s["false_accept_count"] += row["cnt"]
        elif cls == "TRUE_ACCEPT":
            s["true_accept_count"] += row["cnt"]

    for key, s in stats.items():
        rejects = s["false_reject_count"] + s["true_reject_count"]
        accepts = s["false_accept_count"] + s["true_accept_count"]
        s["false_reject_rate"] = s["false_reject_count"] / max(rejects, 1)
        s["false_accept_rate"] = s["false_accept_count"] / max(accepts, 1)

    return stats
