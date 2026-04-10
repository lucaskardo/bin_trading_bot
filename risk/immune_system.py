"""
Phase 2 — Immune system.

The bot gets stronger from every error:
  1. Errors are categorized (network / data / logic / exchange / resource)
  2. Per-component health scores decay on error, restore on success
  3. Recurrence detector triggers auto-remediation after 3+ same errors/hour
  4. Successful remediations are stored in immune_memory so the bot boots
     already hardened against its own history of failures

All public functions are safe to call from try/except — they never raise.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

COMPONENTS = [
    "forecast_pipeline",
    "orderbook_pipeline",
    "signal_generator",
    "executor",
    "settlement",
]

HEALTH_DECAY = 0.10      # health lost per error
HEALTH_RESTORE = 0.05    # health gained per successful step
HEALTH_DEGRADED = 0.50   # below this: scale down position sizes
HEALTH_SKIP = 0.20       # below this: skip that component entirely

# Keyword patterns for each category (checked in order; first match wins)
_NETWORK = ("timeout", "timed out", "connection", "refused", "unreachable", "ssl",
            "dns", "socket", "network", "connect")
_DATA    = ("keyerror", "key error", "attributeerror", "attribute error",
            "null", "none", "missing", "no forecast", "no data", "nan",
            "invalid", "empty", "index error", "indexerror")
_EXCHANGE = ("rejected", "rate limit", "unauthorized", "forbidden",
             "order", "fill", "insufficient", "balance", "exchange", "403", "401")
_RESOURCE = ("locked", "database", "sqlite", "disk", "space", "memory",
             "oom", "vacuum", "io error", "ioerror", "full")
_LOGIC    = ("assertion", "assertionerror", "assert", "impossible",
             "inconsistent", "negative", "divide by zero", "zerodivision",
             "overflow", "unexpected state")


# ---------------------------------------------------------------------------
# Error classifier
# ---------------------------------------------------------------------------

def classify_error(error_type: str, error_message: str) -> str:
    """Classify an error into one of five categories.

    Checks error_type first (more specific), then falls back to
    scanning the lowercased error_message for keyword patterns.
    Returns one of: 'network', 'data', 'exchange', 'resource', 'logic'.
    """
    combined = f"{error_type} {error_message}".lower()

    # Check in order of specificity
    for pattern in _NETWORK:
        if pattern in combined:
            return "network"
    for pattern in _EXCHANGE:
        if pattern in combined:
            return "exchange"
    for pattern in _RESOURCE:
        if pattern in combined:
            return "resource"
    for pattern in _LOGIC:
        if pattern in combined:
            return "logic"
    for pattern in _DATA:
        if pattern in combined:
            return "data"

    return "logic"   # unknown errors default to logic


# ---------------------------------------------------------------------------
# Component health
# ---------------------------------------------------------------------------

def load_component_health(health_path: Path) -> dict[str, float]:
    """Load component health scores from health.json.

    Returns a dict with all components at 1.0 if the file doesn't exist
    or is missing the component_health key.
    """
    try:
        if Path(health_path).exists():
            data = json.loads(Path(health_path).read_text())
            stored = data.get("component_health", {})
            # Fill missing components at 1.0
            return {c: float(stored.get(c, 1.0)) for c in COMPONENTS}
    except Exception:
        pass
    return {c: 1.0 for c in COMPONENTS}


def save_component_health(health_path: Path, scores: dict[str, float]) -> None:
    """Merge component health scores into health.json (preserves other keys)."""
    try:
        hp = Path(health_path)
        hp.parent.mkdir(parents=True, exist_ok=True)
        data: dict = {}
        if hp.exists():
            try:
                data = json.loads(hp.read_text())
            except Exception:
                pass
        data["component_health"] = {c: round(scores.get(c, 1.0), 4) for c in COMPONENTS}
        hp.write_text(json.dumps(data, indent=2))
    except Exception:
        pass


def update_component_health(
    health_path: Path,
    component: str,
    success: bool,
) -> dict[str, float]:
    """Update one component's health score and persist. Returns all scores.

    Errors: -0.10  |  Success: +0.05  |  Clamped to [0.0, 1.0]
    """
    scores = load_component_health(health_path)
    if component in scores:
        if success:
            scores[component] = min(1.0, scores[component] + HEALTH_RESTORE)
        else:
            scores[component] = max(0.0, scores[component] - HEALTH_DECAY)
    save_component_health(health_path, scores)
    return scores


# ---------------------------------------------------------------------------
# Recurrence detector
# ---------------------------------------------------------------------------

def detect_recurrence(
    conn: sqlite3.Connection,
    window_hours: float = 1.0,
    threshold: int = 3,
) -> list[dict[str, Any]]:
    """Find error category+component pairs that breach the recurrence threshold.

    Queries error_journal for the last `window_hours`. Returns a list of
    dicts: {category, component, count} for pairs with count >= threshold.
    """
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
        rows = conn.execute(
            """
            SELECT category, component, COUNT(*) as cnt
            FROM error_journal
            WHERE timestamp >= ?
              AND category IS NOT NULL
              AND category != ''
              AND component IS NOT NULL
              AND component != ''
            GROUP BY category, component
            HAVING cnt >= ?
            """,
            (cutoff, threshold),
        ).fetchall()
        return [
            {"category": r["category"], "component": r["component"], "count": r["cnt"]}
            for r in rows
        ]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Auto-remediation
# ---------------------------------------------------------------------------

_REMEDIATION_MAP: dict[str, dict[str, Any]] = {
    "network":  {"action": "skip_api",      "description": "Skip degraded API this cycle"},
    "data":     {"action": "reduce_confidence", "description": "Reduce confidence for degraded source"},
    "exchange": {"action": "pause_trades",  "description": "Pause new trades for 3 cycles"},
    "logic":    {"action": "halt_component","description": "Halt the specific component"},
    "resource": {"action": "vacuum",        "description": "Run VACUUM and archive old data"},
}


def auto_remediate(
    conn: sqlite3.Connection,
    recurrences: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Given a list of recurrence dicts, return remediation actions.

    Never raises — all logic is inside try/except.
    Returns list of {category, component, action, description} dicts.
    """
    actions: list[dict[str, Any]] = []
    if not recurrences:
        return actions
    try:
        for rec in recurrences:
            category = rec.get("category", "")
            component = rec.get("component", "")
            if not category:
                continue
            template = _REMEDIATION_MAP.get(category, _REMEDIATION_MAP["logic"])
            action = {
                "category": category,
                "component": component,
                "action": template["action"],
                "description": template["description"],
                "count": rec.get("count", 0),
            }
            actions.append(action)

            # Apply side effects
            try:
                if template["action"] == "vacuum":
                    conn.execute("VACUUM")
            except Exception:
                pass

    except Exception:
        pass

    return actions


# ---------------------------------------------------------------------------
# Immune memory
# ---------------------------------------------------------------------------

def record_remediation(
    conn: sqlite3.Connection,
    category: str,
    component: str,
    action: str,
    success: bool,
) -> None:
    """Record a remediation outcome in immune_memory. Never raises."""
    try:
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """INSERT INTO immune_memory (timestamp, category, component, action, success)
               VALUES (?,?,?,?,?)""",
            (now, category, component, action, 1 if success else 0),
        )
        conn.commit()
    except Exception:
        pass


def check_observational_mode_triggers(
    conn: sqlite3.Connection,
    recent_window: int = 10,
    loss_streak_threshold: int = 5,
    drawdown_threshold_pct: float = 0.15,
) -> dict[str, Any]:
    """
    Check whether the bot should enter observational mode (no new trades).

    Triggers:
      1. Loss streak: N consecutive LOST positions in recent_window trades
      2. Drawdown: total realized_pnl in recent_window trades < -drawdown_threshold_pct * bankroll

    Returns:
        {"observational": bool, "reason": str | None, "details": dict}
    Never raises.
    """
    result: dict[str, Any] = {"observational": False, "reason": None, "details": {}}
    try:
        # Fetch recent closed positions (paper+live only)
        rows = conn.execute(
            """SELECT status, realized_pnl
               FROM positions
               WHERE status IN ('WON', 'LOST')
                 AND (source_env IN ('paper', 'live') OR source_env IS NULL)
               ORDER BY closed_at DESC
               LIMIT ?""",
            (recent_window,),
        ).fetchall()

        if not rows:
            return result

        statuses = [r[0] for r in rows]
        pnls = [float(r[1] or 0.0) for r in rows]

        # Loss streak check
        consecutive_losses = 0
        for s in statuses:
            if s == "LOST":
                consecutive_losses += 1
            else:
                break
        if consecutive_losses >= loss_streak_threshold:
            result["observational"] = True
            result["reason"] = f"loss_streak_{consecutive_losses}"
            result["details"]["consecutive_losses"] = consecutive_losses
            return result

        # Drawdown check
        total_pnl = sum(pnls)
        if total_pnl < 0:
            try:
                bankroll_row = conn.execute(
                    "SELECT bankroll FROM portfolio WHERE id=1"
                ).fetchone()
                bankroll = float(bankroll_row[0]) if bankroll_row else 1000.0
            except Exception:
                bankroll = 1000.0
            if bankroll > 0 and abs(total_pnl) / bankroll >= drawdown_threshold_pct:
                result["observational"] = True
                result["reason"] = f"drawdown_{abs(total_pnl):.2f}_of_{bankroll:.2f}"
                result["details"]["total_pnl_window"] = total_pnl
                result["details"]["bankroll"] = bankroll
                return result

    except Exception:
        pass
    return result


def apply_immune_memory(conn: sqlite3.Connection) -> dict[str, Any]:
    """Load known successful remediations and return as an adjustments dict.

    Called on startup so the bot boots already hardened. Returns:
    {
        "pause_trades": bool,
        "skip_apis": list[str],    # component names
        "reduce_confidence": bool,
    }
    Never raises.
    """
    result: dict[str, Any] = {
        "pause_trades": False,
        "skip_apis": [],
        "reduce_confidence": False,
    }
    try:
        _cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        rows = conn.execute(
            """SELECT category, component, action
               FROM immune_memory
               WHERE success = 1
                 AND timestamp >= ?
               ORDER BY timestamp DESC""",
            (_cutoff_24h,),
        ).fetchall()
        for row in rows:
            action = row["action"]
            component = row["component"]
            if action == "pause_trades":
                result["pause_trades"] = True
            elif action == "skip_api" and component:
                if component not in result["skip_apis"]:
                    result["skip_apis"].append(component)
            elif action == "reduce_confidence":
                result["reduce_confidence"] = True
    except Exception:
        pass
    return result
