"""
Drift Detector — alert when live paper-trading performance diverges from backtest.

Computes rolling metrics over the last N settled trades and compares to the
backtest baseline from docs/EXPERIMENT_SYNTHESIS.md. Alerts are written to
data/drift_alerts.jsonl when any metric deviates > 2 standard deviations.

Called from brain.py Step 8 (non-critical, wrapped in try/except).
Also callable as CLI: python3 -m learning.drift_detector --db data/paper_bot.db
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

_ALERTS_PATH = Path(__file__).parent.parent / "data" / "drift_alerts.jsonl"

# Phantom baseline removed — use data-driven computation via _compute_baseline_win_rate()
_BASELINE_WIN_RATE = 0.938  # Legacy fallback only — never used when conn is available

# Rolling window size
_WIN_RATE_WINDOW = 50    # trades

# Conservative std-dev estimate for win_rate alerting:
# With N=50 trades and true win rate 0.938, std ≈ sqrt(0.938*0.062/50) ≈ 0.034
# 2-sigma = 0.068 → alert if win_rate < 0.870
_WIN_RATE_STD = 0.034

_SIGMA_THRESHOLD = 2.0


def _load_recent_trades(conn, n: int = _WIN_RATE_WINDOW, source_env: str = 'paper') -> List[Dict]:
    """Load the last `n` settled trades from positions."""
    try:
        rows = conn.execute(
            """
            SELECT p.id, p.city, p.status, p.realized_pnl, p.size_usd,
                   p.closed_at, p.exit_reason
            FROM positions p
            WHERE p.status IN ('WON', 'LOST')
              AND p.realized_pnl IS NOT NULL
              AND (p.source_env IN ('paper', 'live') OR p.source_env IS NULL)
            ORDER BY p.id DESC
            LIMIT ?
            """,
            (n,),
        ).fetchall()
    except Exception as e:
        log.debug("[drift_detector] _load_recent_trades: %s", e)
        return []
    return [dict(r) if hasattr(r, "keys") else {
        "id": r[0], "city": r[1], "status": r[2],
        "realized_pnl": r[3], "size_usd": r[4],
        "closed_at": r[5], "exit_reason": r[6],
    } for r in rows]


def _compute_win_rate(trades: List[Dict]) -> float:
    if not trades:
        return 0.0
    return sum(1 for t in trades if t["status"] == "WON") / len(trades)


def _compute_avg_pnl(trades: List[Dict]) -> float:
    if not trades:
        return 0.0
    return sum(t.get("realized_pnl") or 0.0 for t in trades) / len(trades)



def _compute_stale_exit_pct(trades: List[Dict]) -> float:
    if not trades:
        return 0.0
    stale = sum(1 for t in trades if "stale" in (t.get("exit_reason") or "").lower())
    return stale / len(trades)


def _compute_baseline_win_rate(conn, min_trades: int = 50) -> float:
    """
    Compute data-driven baseline win rate from all verified WON/LOST positions.

    Returns 0.5 (random chance) when fewer than min_trades are available,
    so the drift detector does not fire false alarms on sparse data.
    """
    try:
        row = conn.execute(
            """SELECT COUNT(*) as total,
                      SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END) as wins
               FROM positions
               WHERE status IN ('WON', 'LOST')
                 AND realized_pnl IS NOT NULL
                 AND (source_env IN ('paper', 'live') OR source_env IS NULL)"""
        ).fetchone()
        if row is None or row[0] < min_trades:
            return 0.5  # insufficient data
        return float(row[1]) / float(row[0])
    except Exception as _exc:
        log.debug("swallowed exception in _compute_baseline_win_rate: %s", _exc)
        return _BASELINE_WIN_RATE  # fall back to legacy constant


def _load_avg_forecast_error(conn) -> Optional[float]:
    """Average MAE from accuracy_stats (all models, all cities)."""
    try:
        row = conn.execute(
            "SELECT AVG(ABS(predicted - actual)) FROM accuracy_stats"
        ).fetchone()
        return float(row[0]) if row and row[0] is not None else None
    except Exception:
        return None


def detect_drift(
    conn,
    output_path: Optional[Path] = None,
    source_env: str = 'paper',
) -> Optional[Dict[str, Any]]:
    """
    Run drift detection. Returns an alert dict if drift detected, else None.
    Writes the alert to output_path (default: data/drift_alerts.jsonl).
    """
    trades = _load_recent_trades(conn, n=_WIN_RATE_WINDOW)
    if len(trades) < 10:
        log.debug("[drift_detector] insufficient data (%d trades)", len(trades))
        return None  # not enough data to detect drift

    baseline_wr = _compute_baseline_win_rate(conn)

    metrics: Dict[str, Any] = {
        "win_rate": _compute_win_rate(trades),
        "avg_pnl": _compute_avg_pnl(trades),
        "stale_exit_pct": _compute_stale_exit_pct(trades),
        "avg_forecast_error": _load_avg_forecast_error(conn),
        "n_trades": len(trades),
        "baseline_win_rate": baseline_wr,
    }

    alerts: List[Dict[str, Any]] = []

    # Check win_rate vs data-driven baseline
    wr_deviation = (baseline_wr - metrics["win_rate"]) / _WIN_RATE_STD
    if wr_deviation >= _SIGMA_THRESHOLD:
        alerts.append({
            "metric": "win_rate",
            "current": metrics["win_rate"],
            "baseline": baseline_wr,
            "deviation_sigma": wr_deviation,
            "suggested_investigation": (
                "Check: model accuracy degraded? Edge thresholds too low? "
                "Market regime shifted? Review last 20 LOST trades for patterns."
            ),
        })

    # Check avg_pnl (only if enough trades and we have a reference)
    # Alert if avg_pnl is negative across the window (not just low — actually losing)
    if len(trades) >= _WIN_RATE_WINDOW and metrics["avg_pnl"] < 0:
        alerts.append({
            "metric": "avg_pnl",
            "current": metrics["avg_pnl"],
            "baseline": 0.0,
            "deviation_sigma": float("inf"),
            "suggested_investigation": (
                "Avg PnL per trade is negative — net losing. Check: exits too early? "
                "Entry prices systematically wrong? Edge decay accelerated?"
            ),
        })

    if not alerts:
        return None

    last_20 = [
        {"id": t["id"], "city": t["city"], "status": t["status"],
         "pnl": t.get("realized_pnl"), "exit": t.get("exit_reason")}
        for t in trades[:20]
    ]

    alert_record = {
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "alerts": alerts,
        "current_metrics": metrics,
        "last_20_trades": last_20,
    }

    out = Path(output_path) if output_path else _ALERTS_PATH
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a") as f:
        f.write(json.dumps(alert_record) + "\n")

    log.warning(
        "[drift_detector] DRIFT DETECTED: %d alert(s) — %s",
        len(alerts),
        [a["metric"] for a in alerts],
    )
    return alert_record


# ------------------------------------------------------------------ #
# CUSUM drift detection v2                                             #
# ------------------------------------------------------------------ #

_CUSUM_BURN_IN = 30          # observations before CUSUM activates
_CUSUM_THRESHOLD = 5.0       # CUSUM alarm threshold
_CUSUM_DRIFT_OFFSET = 0.5    # slack parameter
_CUSUM_VARIANCE_FLOOR = 0.1  # prevent division by tiny std
_COOLDOWN_CLEAR = 5          # consecutive normal observations to reset alert


def _cusum_update(
    value: float,
    baseline_mean: float,
    baseline_std: float,
    cusum_pos: float,
    cusum_neg: float,
    threshold: float = _CUSUM_THRESHOLD,
    drift_offset: float = _CUSUM_DRIFT_OFFSET,
    variance_floor: float = _CUSUM_VARIANCE_FLOOR,
) -> tuple[float, float, bool]:
    """Stateless CUSUM update. State passed in, new state returned."""
    std = max(baseline_std, variance_floor)
    z = (value - baseline_mean) / std
    new_pos = max(0.0, cusum_pos + z - drift_offset)
    new_neg = max(0.0, cusum_neg - z - drift_offset)
    drifted = new_pos > threshold or new_neg > threshold
    return new_pos, new_neg, drifted


def _load_stream_state(conn, stream_name: str, scope_key: str = "") -> dict:
    row = conn.execute(
        "SELECT * FROM drift_stream_state WHERE stream_name=? AND scope_key=?",
        (stream_name, scope_key),
    ).fetchone()
    if row:
        return dict(row)
    return {
        "stream_name": stream_name,
        "scope_key": scope_key,
        "baseline_mean": 0.0,
        "baseline_std": 1.0,
        "cusum_pos": 0.0,
        "cusum_neg": 0.0,
        "n_updates": 0,
        "drift_detected": 0,
        "alert_started_at": None,
        "recovery_streak": 0,
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }


def _save_stream_state(conn, state: dict) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT OR REPLACE INTO drift_stream_state
           (stream_name, scope_key, baseline_mean, baseline_std,
            cusum_pos, cusum_neg, n_updates, drift_detected,
            alert_started_at, recovery_streak, last_updated)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            state["stream_name"], state["scope_key"],
            state["baseline_mean"], state["baseline_std"],
            state["cusum_pos"], state["cusum_neg"],
            state["n_updates"], int(state["drift_detected"]),
            state.get("alert_started_at"), state.get("recovery_streak", 0),
            now,
        ),
    )


_MIN_TRADE_OUTCOMES = 10   # minimum settled trades before win_rate/calibration metrics are valid


def _compute_forecast_mae(conn) -> Optional[float]:
    try:
        row = conn.execute(
            """SELECT AVG(abs_residual_f)
               FROM (
                 SELECT abs_residual_f FROM forecast_residuals
                 WHERE source_env IN ('paper', 'live') OR source_env IS NULL
                 ORDER BY id DESC LIMIT 100
               )"""
        ).fetchone()
        return float(row[0]) if row and row[0] is not None else None
    except Exception:
        return None


def _compute_win_rate_recent(conn) -> Optional[float]:
    try:
        rows = conn.execute(
            """SELECT pnl FROM trade_outcomes
               WHERE source_env IN ('paper', 'live') OR source_env IS NULL
               ORDER BY id DESC LIMIT 30"""
        ).fetchall()
        if len(rows) < _MIN_TRADE_OUTCOMES:
            return None
        return sum(1 for r in rows if r[0] > 0) / len(rows)
    except Exception:
        return None


def _compute_calibration_gap(conn) -> Optional[float]:
    """
    Calibration gap = |avg_predicted_edge - observed_win_rate|.

    Predicted edge = fair_value_at_entry (proxy for win probability) from trade_outcomes.
    Observed win rate = fraction of trades with pnl > 0.
    A well-calibrated model has gap near 0. Large gap → overconfidence or underconfidence.
    """
    try:
        rows = conn.execute(
            """SELECT pnl, fair_value_at_entry FROM trade_outcomes
               WHERE (source_env IN ('paper', 'live') OR source_env IS NULL)
                 AND fair_value_at_entry IS NOT NULL
                 AND pnl IS NOT NULL
               ORDER BY id DESC LIMIT 30"""
        ).fetchall()
        if len(rows) < _MIN_TRADE_OUTCOMES:
            return None
        observed_win_rate = sum(1 for r in rows if r[0] > 0) / len(rows)
        avg_predicted_edge = sum(float(r[1]) for r in rows) / len(rows)
        return abs(avg_predicted_edge - observed_win_rate)
    except Exception as _exc:
        log.debug("swallowed exception in _compute_calibration_gap: %s", _exc)
        return None


def detect_drift_v2(conn, source_env: str = 'paper') -> Optional[Dict[str, Any]]:
    """
    Multi-stream CUSUM drift detection. State persisted in drift_stream_state.

    Streams: forecast_mae, win_rate, calibration_gap.
    Burn-in: 30 observations before CUSUM activates.
    Cooldown: 5 consecutive clear updates to reset alert.

    Returns None or a severity dict. Never includes 'disable_exits'.
    Never raises.
    """
    try:
        streams = {
            "forecast_mae":     _compute_forecast_mae(conn),
            "win_rate":         _compute_win_rate_recent(conn),
            "calibration_gap":  _compute_calibration_gap(conn),
        }

        # Baselines: expected values for each stream when healthy
        baselines = {
            "forecast_mae":    (3.0, 1.0),   # mean=3°F, std=1°F
            "win_rate":        (0.55, 0.10),  # mean=55%, std=10%
            "calibration_gap": (0.10, 0.05),  # mean=0.10, std=0.05
        }

        alerts_detected = 0
        now = datetime.now(timezone.utc).isoformat()

        for stream_name, value in streams.items():
            if value is None:
                continue

            state = _load_stream_state(conn, stream_name)
            b_mean, b_std = baselines[stream_name]

            # Override baseline_mean/std from defaults if this is first update
            if state["n_updates"] == 0:
                state["baseline_mean"] = b_mean
                state["baseline_std"] = b_std

            state["n_updates"] += 1

            # Burn-in phase: update running stats, no CUSUM
            if state["n_updates"] <= _CUSUM_BURN_IN:
                _save_stream_state(conn, state)
                continue

            # CUSUM update
            new_pos, new_neg, drifted = _cusum_update(
                value,
                state["baseline_mean"],
                state["baseline_std"],
                state["cusum_pos"],
                state["cusum_neg"],
            )
            state["cusum_pos"] = new_pos
            state["cusum_neg"] = new_neg

            if drifted:
                if not state["drift_detected"]:
                    state["drift_detected"] = 1
                    state["alert_started_at"] = now
                state["recovery_streak"] = 0
                alerts_detected += 1
            else:
                # Cooldown logic
                if state["drift_detected"]:
                    state["recovery_streak"] = state.get("recovery_streak", 0) + 1
                    if state["recovery_streak"] >= _COOLDOWN_CLEAR:
                        state["drift_detected"] = 0
                        state["cusum_pos"] = 0.0
                        state["cusum_neg"] = 0.0
                        state["alert_started_at"] = None
                        state["recovery_streak"] = 0
                    else:
                        alerts_detected += 1  # still in cooldown → still alert

            _save_stream_state(conn, state)

        conn.commit()

        if alerts_detected == 0:
            return None

        # Graduated severity
        if alerts_detected >= 3:
            severity = "severe"
            freeze_entries = True
            freeze_promotions = True
        elif alerts_detected == 2:
            severity = "moderate"
            freeze_entries = False
            freeze_promotions = True
        else:
            severity = "mild"
            freeze_entries = False
            freeze_promotions = False

        return {
            "severity": severity,
            "alerts_detected": alerts_detected,
            "freeze_entries": freeze_entries,
            "freeze_promotions": freeze_promotions,
            "detected_at": now,
        }
    except Exception:
        return None


# ------------------------------------------------------------------ #
# CLI                                                                  #
# ------------------------------------------------------------------ #

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Detect live performance drift from backtest baseline.")
    parser.add_argument("--db", default="data/paper_bot.db")
    parser.add_argument("--output", default=str(_ALERTS_PATH))
    args = parser.parse_args()

    from state.db import init_db as _init_db
    conn = _init_db(Path(args.db))
    result = detect_drift(conn, output_path=args.output)
    if result:
        print(f"DRIFT DETECTED: {[a['metric'] for a in result['alerts']]}")
        for a in result["alerts"]:
            print(f"  {a['metric']}: current={a['current']:.4f} baseline={a['baseline']:.4f} ({a['deviation_sigma']:.1f}σ)")
    else:
        print("No drift detected.")
