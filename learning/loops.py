"""
Phase 3 — Self-improving learning loops.

After every batch of settlements, the bot automatically adjusts:
  1. compute_accuracy_stats  — MAE per city/model → accuracy_stats table
  2. get_model_weights        — inverse-MAE weights for consensus (≥20 samples)
  3. compute_confidence_calibration — win-rate vs assigned confidence → multiplier
  4. apply_confidence_calibration   — lookup + apply calibration at call time
  5. evolve_params            — test ±10% on key params, apply if >5% improvement
  6. run_regret_analysis      — flag filtered signals that would have been profitable

All public functions are safe to call from try/except — they never raise.
"""

from __future__ import annotations

import logging
import random as _random
import sqlite3
from datetime import datetime, timezone, timedelta
from typing import Any

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 1. Accuracy stats — MAE per city/model
# ---------------------------------------------------------------------------

def compute_accuracy_stats(conn: sqlite3.Connection, source_env: str = 'paper') -> None:
    """Compute per-city per-model MAE from forecasts + settlements.

    Results are written to the accuracy_stats table (upsert).
    Runs best-effort — never raises.
    """
    try:
        now = datetime.now(timezone.utc).isoformat()
        rows = conn.execute(
            """
            SELECT f.city, f.model_name,
                   AVG(ABS(f.predicted_high_f - s.actual_high_f)) AS mae,
                   COUNT(*) AS n
            FROM forecasts f
            JOIN settlement_cache s
              ON s.city = f.city AND s.target_date = f.target_date
            WHERE f.predicted_high_f IS NOT NULL
              AND s.actual_high_f IS NOT NULL
              AND (f.source_env IN ('paper', 'live') OR f.source_env IS NULL)
            GROUP BY f.city, f.model_name
            """,
        ).fetchall()
        for row in rows:
            conn.execute(
                """
                INSERT INTO accuracy_stats (city, model_name, mae, n, computed_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(city, model_name) DO UPDATE SET
                    mae = excluded.mae,
                    n   = excluded.n,
                    computed_at = excluded.computed_at
                """,
                (row["city"], row["model_name"], float(row["mae"]), int(row["n"]), now),
            )
        conn.commit()
    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)


def get_model_weights(
    conn: sqlite3.Connection,
    city: str,
    min_samples: int = 20,
) -> dict[str, float]:
    """Return inverse-MAE weights for each model in the given city.

    Returns an empty dict (→ equal weights) when fewer than min_samples exist
    for any model, so callers can detect the "not enough data" case.
    Never raises.
    """
    try:
        rows = conn.execute(
            "SELECT model_name, mae, n FROM accuracy_stats WHERE city = ?",
            (city,),
        ).fetchall()
        if not rows:
            return {}
        # All models must have ≥ min_samples to activate weighting
        if any(int(r["n"]) < min_samples for r in rows):
            return {}
        return {
            r["model_name"]: 1.0 / max(0.1, float(r["mae"]))
            for r in rows
        }
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# 2. Confidence auto-calibration
# ---------------------------------------------------------------------------

def compute_confidence_calibration(
    conn: sqlite3.Connection,
    min_samples: int = 50,
    source_env: str = 'paper',
) -> None:
    """Compare assigned confidence against actual win rates per bucket.

    Computes multiplier = actual_win_rate / confidence_bucket for each 0.1 bucket.
    Writes results to confidence_calibration table.
    Never raises.
    """
    try:
        now = datetime.now(timezone.utc).isoformat()
        # Join predictions → positions to get (confidence, won/lost)
        rows = conn.execute(
            """
            SELECT ROUND(p.confidence * 10) / 10.0 AS bucket,
                   COUNT(*) AS n,
                   AVG(CASE WHEN pos.realized_pnl > 0 THEN 1.0 ELSE 0.0 END) AS win_rate
            FROM predictions p
            JOIN positions pos ON pos.prediction_id = p.id
            WHERE p.confidence IS NOT NULL
              AND pos.realized_pnl IS NOT NULL
              AND pos.status IN ('WON', 'LOST')
              AND (pos.source_env IN ('paper', 'live') OR pos.source_env IS NULL)
            GROUP BY bucket
            HAVING n >= ?
            """,
            (min_samples,),
        ).fetchall()

        for row in rows:
            bucket = float(row["bucket"])
            win_rate = float(row["win_rate"])
            n = int(row["n"])
            # Multiplier: if win_rate < bucket → overconfident → shrink
            # Clamp to [0.5, 1.5] to avoid wild swings
            multiplier = max(0.5, min(1.5, win_rate / max(bucket, 0.01)))
            conn.execute(
                """
                INSERT INTO confidence_calibration
                    (confidence_bucket, actual_win_rate, trade_count, multiplier, computed_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(confidence_bucket) DO UPDATE SET
                    actual_win_rate = excluded.actual_win_rate,
                    trade_count     = excluded.trade_count,
                    multiplier      = excluded.multiplier,
                    computed_at     = excluded.computed_at
                """,
                (bucket, win_rate, n, multiplier, now),
            )
        conn.commit()
    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)


def apply_confidence_calibration(
    conn: sqlite3.Connection,
    confidence: float,
) -> float:
    """Return calibrated confidence using the stored multiplier for this bucket.

    Falls back to the raw confidence when no calibration data exists.
    Never raises.
    """
    try:
        bucket = round(confidence * 10) / 10.0
        row = conn.execute(
            "SELECT multiplier FROM confidence_calibration WHERE confidence_bucket = ?",
            (bucket,),
        ).fetchone()
        if row is not None:
            result = confidence * float(row["multiplier"])
            return max(0.01, min(0.99, result))
    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)
    return max(0.01, min(0.99, confidence))


# ---------------------------------------------------------------------------
# 3. Rolling parameter evolution
# ---------------------------------------------------------------------------

_EVOLVABLE_PARAMS = [
    "min_executable_edge",
    "base_std_f",
    "max_kelly_fraction",
    "bracket_distance_min_f",
    "near_settlement_edge",
]


def evolve_params(
    conn: sqlite3.Connection,
    params: Any,
    min_settlements: int = 50,
    source_env: str = 'paper',
) -> Any:
    """Test ±10% on key params against recent trades. Apply if PnL improves > 5%.

    Returns the (possibly updated) Params object. The original is never mutated —
    dataclasses.replace() is used. All changes are persisted to param_versions.
    Never raises.
    """
    import dataclasses

    try:
        # Count recent settlements
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM positions WHERE status IN ('WON','LOST') "
            "AND realized_pnl IS NOT NULL "
            "AND (source_env IN ('paper', 'live') OR source_env IS NULL)"
        ).fetchone()
        n_settlements = int(row["n"]) if row else 0

        if n_settlements < min_settlements:
            return params

        # Compute baseline: average PnL of last 50 settled trades
        baseline_rows = conn.execute(
            "SELECT realized_pnl FROM positions WHERE status IN ('WON','LOST') "
            "AND realized_pnl IS NOT NULL "
            "AND (source_env IN ('paper', 'live') OR source_env IS NULL) "
            "ORDER BY closed_at DESC LIMIT 50"
        ).fetchall()
        if not baseline_rows:
            return params
        baseline_pnl = sum(float(r["realized_pnl"]) for r in baseline_rows) / len(baseline_rows)

        current_params = params
        now = datetime.now(timezone.utc).isoformat()

        # OPE evaluator — fit once, used as secondary veto inside the loop
        _ope = None
        try:
            from research.ope import DirectMethodEvaluator
            _ope = DirectMethodEvaluator()
            if not _ope.fit(conn, min_trades=50):
                _ope = None
        except Exception:
            _ope = None

        # Get current version number
        vrow = conn.execute(
            "SELECT MAX(version) AS v FROM param_versions"
        ).fetchone()
        version = (int(vrow["v"]) + 1) if vrow and vrow["v"] is not None else 1

        for key in _EVOLVABLE_PARAMS:
            current_val = getattr(current_params, key, None)
            if current_val is None or current_val <= 0:
                continue

            best_val = current_val
            best_improvement = 0.0

            for delta_pct in (-0.10, +0.10):
                candidate_val = current_val * (1.0 + delta_pct)
                # Estimate impact: for min_executable_edge, count trades that would
                # be included/excluded under the candidate threshold
                simulated_pnl = _simulate_param_pnl(
                    conn, key, current_val, candidate_val, baseline_rows
                )
                if baseline_pnl != 0:
                    improvement = (simulated_pnl - baseline_pnl) / abs(baseline_pnl)
                else:
                    improvement = 0.0

                if improvement > 0.02 and improvement > best_improvement and \
                   _bootstrap_significant(baseline_rows, simulated_pnl):
                    best_improvement = improvement
                    best_val = candidate_val

            if best_val != current_val:
                # OPE secondary veto — block if direct-method estimate is unfavourable
                try:
                    if _ope is not None and _ope.veto_promotion(conn, key, current_val, best_val):
                        log.info("[evolve_params] OPE vetoed %s %.4f→%.4f", key, current_val, best_val)
                        continue
                except Exception as _exc:
                    log.debug("swallowed exception: %s", _exc)

                current_params = dataclasses.replace(current_params, **{key: best_val})
                conn.execute(
                    "INSERT INTO param_versions "
                    "(version, key, old_value, new_value, improvement_pct, evidence_n, applied_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (version, key, current_val, best_val,
                     best_improvement * 100.0, n_settlements, now),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO promoted_params (key, value, source_exp, promoted_at) "
                    "VALUES (?, ?, ?, ?)",
                    (key, best_val, f"evolve_v{version}", now),
                )
        conn.commit()
        return current_params

    except Exception:
        return params


def _simulate_param_pnl(
    conn: sqlite3.Connection,
    key: str,
    current_val: float,
    candidate_val: float,
    baseline_rows: list,
) -> float:
    """Counterfactual simulation using actual trade data.

    For threshold params: look at marginal trades near the threshold boundary.
    For kelly_fraction: scale PnL proportionally.
    For base_std_f: no direct counterfactual, return baseline.
    Never raises.
    """
    try:
        baseline_pnl = sum(float(r["realized_pnl"]) for r in baseline_rows) / max(1, len(baseline_rows))

        if key == "min_executable_edge":
            return _simulate_threshold(conn, "edge_at_entry", current_val, candidate_val, baseline_pnl)

        elif key == "bracket_distance_min_f":
            return _simulate_threshold(conn, "distance_to_threshold_f", current_val, candidate_val, baseline_pnl)

        elif key == "near_settlement_edge":
            lo = min(current_val, candidate_val)
            hi = max(current_val, candidate_val)
            marginal = conn.execute(
                """SELECT realized_pnl FROM positions
                   WHERE status IN ('WON','LOST') AND realized_pnl IS NOT NULL
                     AND edge_at_entry IS NOT NULL
                     AND (lead_hours_at_entry < 6 OR lead_hours_at_entry >= 72)
                     AND edge_at_entry >= ? AND edge_at_entry < ?
                     AND (source_env IN ('paper', 'live') OR source_env IS NULL)
                     AND NOT EXISTS (
                         SELECT 1 FROM sidecar_stages ss
                         WHERE ss.name = positions.strategy_name
                           AND ss.quarantine_start_at IS NOT NULL
                           AND positions.opened_at < ss.quarantine_start_at
                     )""",
                (lo, hi),
            ).fetchall()
            if not marginal or len(marginal) < 3:
                return baseline_pnl
            marginal_avg = sum(float(r["realized_pnl"]) for r in marginal) / len(marginal)
            if candidate_val < current_val:
                return baseline_pnl + marginal_avg * 0.1
            else:
                return baseline_pnl - marginal_avg * 0.1

        elif key == "max_kelly_fraction":
            scale = candidate_val / max(current_val, 0.01)
            return sum(float(r["realized_pnl"]) * scale for r in baseline_rows) / max(1, len(baseline_rows))

    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)
    return sum(float(r["realized_pnl"]) for r in baseline_rows) / max(1, len(baseline_rows))


def _simulate_threshold(
    conn: sqlite3.Connection,
    column: str,
    current_val: float,
    candidate_val: float,
    baseline_pnl: float,
) -> float:
    """Generic threshold simulation: what happens if we move the threshold?

    NOTE: `column` is safe from SQL injection because it is hardcoded from
    _EVOLVABLE_PARAMS logic, never derived from user input.
    Never raises.
    """
    try:
        lo = min(current_val, candidate_val)
        hi = max(current_val, candidate_val)
        marginal = conn.execute(
            f"""SELECT realized_pnl FROM positions
                WHERE status IN ('WON','LOST') AND realized_pnl IS NOT NULL
                  AND {column} IS NOT NULL
                  AND {column} >= ? AND {column} < ?
                  AND (source_env IN ('paper', 'live') OR source_env IS NULL)
                  AND NOT EXISTS (
                      SELECT 1 FROM sidecar_stages ss
                      WHERE ss.name = positions.strategy_name
                        AND ss.quarantine_start_at IS NOT NULL
                        AND positions.opened_at < ss.quarantine_start_at
                  )""",
            (lo, hi),
        ).fetchall()
        if not marginal or len(marginal) < 3:
            return baseline_pnl
        marginal_avg = sum(float(r["realized_pnl"]) for r in marginal) / len(marginal)
        if candidate_val < current_val:
            return baseline_pnl + marginal_avg * (len(marginal) / max(1, len(marginal) + 50))
        else:
            return baseline_pnl - marginal_avg * (len(marginal) / max(1, len(marginal) + 50))
    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)
    return baseline_pnl


def _bootstrap_significant(
    baseline_rows: list,
    simulated_pnl: float,
    n_boot: int = 500,
) -> bool:
    """Check if improvement is statistically significant (90% CI above 0).

    Returns True only when the 5th-percentile bootstrap diff is > 0
    (i.e., 90% CI of improvement excludes 0).
    Never raises.
    """
    try:
        pnls = [float(r["realized_pnl"]) for r in baseline_rows]
        n = len(pnls)
        if n < 10:
            return False
        diffs = []
        for _ in range(n_boot):
            sample = _random.choices(pnls, k=n)
            diffs.append(simulated_pnl - sum(sample) / n)
        diffs.sort()
        lower_ci = diffs[int(n_boot * 0.05)]  # 5th percentile
        return lower_ci > 0  # 90% CI excludes 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 4. Regret analysis
# ---------------------------------------------------------------------------

def run_regret_analysis(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Check shadow predictions against settled markets.

    For each shadow prediction where settlement is known, determine if the
    signal was correct and log to regret_log. Returns the newly logged entries.
    Never raises.
    """
    entries: list[dict[str, Any]] = []
    try:
        now = datetime.now(timezone.utc).isoformat()
        # Find shadow predictions for settled markets (outcome not yet recorded)
        rows = conn.execute(
            """
            SELECT p.id, p.ticker, p.city, p.target_date,
                   p.fair_value, p.market_price, p.edge, p.confidence,
                   m.high_f, m.market_type,
                   s.actual_high_f
            FROM predictions p
            JOIN settlement_cache s
              ON s.city = p.city AND s.target_date = p.target_date
            LEFT JOIN markets m
              ON m.id = p.market_id
            WHERE p.is_shadow = 1
              AND p.outcome IS NULL
              AND s.actual_high_f IS NOT NULL
            LIMIT 500
            """,
        ).fetchall()

        for row in rows:
            market_type = (row["market_type"] or "above").lower()
            high_f = row["high_f"]
            actual = row["actual_high_f"]
            fair_value = float(row["fair_value"] or 0.5)
            market_price = float(row["market_price"] or 0.5)

            # Determine if YES would have won
            if high_f is not None and actual is not None:
                if market_type == "above":
                    yes_won = actual >= high_f
                elif market_type == "below":
                    yes_won = actual < high_f  # strict < matches Polymarket settlement
                else:
                    yes_won = False  # band — skip complex logic
            else:
                yes_won = None

            if yes_won is None:
                continue

            # Was the shadow signal bullish (YES) or bearish (NO)?
            signal_was_yes = fair_value > market_price
            would_have_won = (signal_was_yes and yes_won) or (not signal_was_yes and not yes_won)

            # Estimated missed PnL (based on 50¢ per contract notional)
            pnl_missed = 0.50 if would_have_won else -0.50

            conn.execute(
                """INSERT INTO regret_log
                   (timestamp, ticker, city, target_date, filter_reason,
                    would_have_won, pnl_missed, edge_at_filter, confidence_at_filter)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    now, row["ticker"], row["city"], row["target_date"],
                    "shadow",
                    1 if would_have_won else 0,
                    pnl_missed,
                    float(row["edge"] or 0.0),
                    float(row["confidence"] or 0.0),
                ),
            )

            # Mark as analysed so we don't double-log
            conn.execute(
                "UPDATE predictions SET outcome = ? WHERE id = ?",
                ("analysed", row["id"]),
            )

            entries.append({
                "ticker": row["ticker"],
                "city": row["city"],
                "would_have_won": would_have_won,
                "pnl_missed": pnl_missed,
            })

        conn.commit()
    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)
    return entries


# ---------------------------------------------------------------------------
# 6b. Counterfactual analysis — hypothetical PnL for rejected signals
# ---------------------------------------------------------------------------

def run_counterfactual_analysis(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Process signal_log rejected entries against settled markets.

    For each rejected signal where settlement is known and not yet analysed,
    determine if the trade would have won and log to regret_log with the
    original rejection_reason as filter_reason. Uses signal_log_id for
    deduplication so entries are never double-counted.
    Never raises.
    """
    entries: list[dict[str, Any]] = []
    try:
        now = datetime.now(timezone.utc).isoformat()
        # Process all signal_log entries (including shadow and accepted) not yet in regret_log.
        # filter_reason = rejection_reason (NULL for accepted, 'shadow' for shadow, etc.)
        # The health check's eligibility display intentionally excludes shadow from its count
        # (IS NOT 'shadow') but since we write shadow entries here, they appear in regret_log —
        # preventing a false "eligible > 0, regret empty" alarm.
        rows = conn.execute(
            """
            SELECT sl.id, sl.ticker, sl.city, sl.target_date,
                   sl.fair_value, sl.market_price, sl.side,
                   sl.rejection_reason, sl.executable_edge, sl.confidence,
                   sl.threshold_f, sl.market_type,
                   sc.actual_high_f
            FROM signal_log sl
            JOIN settlement_cache sc
              ON sc.city = sl.city AND sc.target_date = sl.target_date
            LEFT JOIN sidecar_stages ss ON sl.strategy_name = ss.name
            WHERE sc.actual_high_f IS NOT NULL
              AND sl.id NOT IN (
                  SELECT signal_log_id FROM regret_log
                  WHERE signal_log_id IS NOT NULL
              )
              AND (sl.source_env IN ('paper', 'live') OR sl.source_env IS NULL)
              AND (
                  ss.quarantine_start_at IS NULL
                  OR sl.cycle_number >= COALESCE(
                      (SELECT MIN(cl.cycle_number) FROM cycle_ledger cl
                       WHERE cl.started_at >= ss.quarantine_start_at),
                      9999999999
                  )
              )
            LIMIT 500
            """,
        ).fetchall()

        for row in rows:
            market_type = (row["market_type"] or "above").lower()
            threshold_f = row["threshold_f"]
            actual = row["actual_high_f"]

            if threshold_f is None or actual is None:
                continue

            # Determine if YES would have won
            if market_type == "above":
                yes_won = actual >= threshold_f
            elif market_type == "below":
                yes_won = actual < threshold_f  # strict < matches Polymarket settlement
            else:
                continue  # band — skip complex logic

            side = (row["side"] or "YES").upper()
            if side == "YES":
                would_have_won = yes_won
            else:
                would_have_won = not yes_won

            pnl_missed = 0.50 if would_have_won else -0.50

            conn.execute(
                """INSERT INTO regret_log
                   (timestamp, ticker, city, target_date, filter_reason,
                    would_have_won, pnl_missed, edge_at_filter, confidence_at_filter,
                    signal_log_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    now, row["ticker"], row["city"], row["target_date"],
                    row["rejection_reason"],
                    1 if would_have_won else 0,
                    pnl_missed,
                    float(row["executable_edge"] or 0.0),
                    float(row["confidence"] or 0.0),
                    row["id"],
                ),
            )

            entries.append({
                "ticker": row["ticker"],
                "city": row["city"],
                "would_have_won": would_have_won,
                "pnl_missed": pnl_missed,
                "filter_reason": row["rejection_reason"],
            })

        conn.commit()
    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)
    return entries


# ---------------------------------------------------------------------------
# 7. Rolling correlation matrix — data-driven VaR inputs
# ---------------------------------------------------------------------------

def compute_rolling_correlations(
    conn: sqlite3.Connection,
    window_days: int = 90,
) -> None:
    """Compute pairwise city temperature correlations from settlement history.

    Uses actual_high_f values from settlement_cache over the last window_days.
    Results written to correlation_matrix (upsert). Requires >= 2 shared dates
    per city pair to compute a correlation. Never raises.
    """
    try:
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).strftime("%Y-%m-%d")

        # Fetch all settlement data within window
        rows = conn.execute(
            "SELECT city, target_date, actual_high_f FROM settlement_cache "
            "WHERE target_date >= ? AND actual_high_f IS NOT NULL "
            "ORDER BY city, target_date",
            (cutoff,),
        ).fetchall()

        # Group by city → {date: temp}
        city_temps: dict[str, dict[str, float]] = {}
        for row in rows:
            city, date, temp = row[0], row[1], float(row[2])
            city_temps.setdefault(city, {})[date] = temp

        cities = sorted(city_temps.keys())
        now = datetime.now(timezone.utc).isoformat()

        for i, city_a in enumerate(cities):
            for city_b in cities[i + 1:]:
                # Find shared dates
                dates_a = set(city_temps[city_a].keys())
                dates_b = set(city_temps[city_b].keys())
                shared = sorted(dates_a & dates_b)
                n = len(shared)
                if n < 2:
                    continue

                temps_a = [city_temps[city_a][d] for d in shared]
                temps_b = [city_temps[city_b][d] for d in shared]

                # Pearson correlation
                mean_a = sum(temps_a) / n
                mean_b = sum(temps_b) / n
                cov = sum((a - mean_a) * (b - mean_b) for a, b in zip(temps_a, temps_b)) / n
                std_a = (sum((a - mean_a) ** 2 for a in temps_a) / n) ** 0.5
                std_b = (sum((b - mean_b) ** 2 for b in temps_b) / n) ** 0.5

                if std_a < 1e-9 or std_b < 1e-9:
                    continue

                corr = max(-1.0, min(1.0, cov / (std_a * std_b)))

                conn.execute(
                    """INSERT OR REPLACE INTO correlation_matrix
                       (city_a, city_b, correlation, sample_size, updated_at)
                       VALUES (?,?,?,?,?)""",
                    (city_a, city_b, corr, n, now),
                )

        conn.commit()
    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)


# ---------------------------------------------------------------------------
# compute_city_performance — per-city win rate, PnL, edge summary
# ---------------------------------------------------------------------------

def compute_city_performance(conn: sqlite3.Connection, source_env: str = 'paper') -> None:
    """Aggregate per-city trade metrics and write to city_performance table.

    Runs best-effort — never raises. Requires ≥3 settled trades per city
    before writing a row (avoids misleading stats from tiny samples).
    """
    try:
        now = datetime.now(timezone.utc).isoformat()
        TERMINAL = ("WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT")

        rows = conn.execute(
            "SELECT city, status, realized_pnl, edge_at_entry "
            "FROM positions WHERE status IN (" + ",".join("?" * len(TERMINAL)) + ")"
            " AND (source_env IN ('paper', 'live') OR source_env IS NULL)",
            TERMINAL,
        ).fetchall()

        # Aggregate per city
        by_city: dict[str, dict] = {}
        for r in rows:
            city = r["city"]
            if not city:
                continue
            if city not in by_city:
                by_city[city] = {"n": 0, "won": 0, "pnls": [], "edges": []}
            by_city[city]["n"] += 1
            if r["status"] == "WON":
                by_city[city]["won"] += 1
            if r["realized_pnl"] is not None:
                by_city[city]["pnls"].append(float(r["realized_pnl"]))
            if r["edge_at_entry"] is not None:
                by_city[city]["edges"].append(float(r["edge_at_entry"]))

        # Pull forecast errors from trade_outcomes
        err_rows = conn.execute(
            "SELECT city, forecast_error FROM trade_outcomes WHERE forecast_error IS NOT NULL"
        ).fetchall()
        city_errors: dict[str, list[float]] = {}
        for r in err_rows:
            city = r["city"]
            if city:
                city_errors.setdefault(city, []).append(float(r["forecast_error"]))

        for city, data in by_city.items():
            if data["n"] < 3:
                continue  # not enough data yet

            win_rate = data["won"] / data["n"] if data["n"] > 0 else None
            avg_pnl = sum(data["pnls"]) / len(data["pnls"]) if data["pnls"] else None
            avg_edge = sum(data["edges"]) / len(data["edges"]) if data["edges"] else None
            errors = city_errors.get(city, [])
            avg_fc_error = sum(errors) / len(errors) if errors else None

            # Recommend raising min_edge if win rate < 45% and enough samples
            recommended_min_edge = None
            if win_rate is not None and data["n"] >= 10 and avg_edge is not None:
                if win_rate < 0.45:
                    recommended_min_edge = round(min(avg_edge * 1.5, 0.10), 3)
                elif win_rate > 0.65:
                    recommended_min_edge = round(max(avg_edge * 0.7, 0.02), 3)

            conn.execute(
                """INSERT OR REPLACE INTO city_performance
                   (city, n_trades, win_rate, avg_pnl, avg_forecast_error,
                    avg_edge, recommended_min_edge, computed_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (city, data["n"], win_rate, avg_pnl, avg_fc_error,
                 avg_edge, recommended_min_edge, now),
            )

        conn.commit()
    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)


# ---------------------------------------------------------------------------
# 7b. Loss autopsy — per-city root-cause classification of LOST trades
# ---------------------------------------------------------------------------

def compute_loss_autopsy(conn: sqlite3.Connection, source_env: str = 'paper') -> None:
    """Group lost trades by root cause per city. Write to loss_autopsy.

    Never raises.
    """
    try:
        rows = conn.execute(
            """SELECT id, city, exit_reason, edge_at_entry, lead_hours_at_entry,
                      model_spread_f, distance_to_threshold_f, hold_time_hours,
                      realized_pnl
               FROM positions
               WHERE status = 'LOST' AND realized_pnl IS NOT NULL
                 AND (source_env IN ('paper', 'live') OR source_env IS NULL)"""
        ).fetchall()
        if not rows:
            return

        from collections import defaultdict
        city_causes: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))

        for r in rows:
            city = r["city"]
            cause = _classify_loss_cause(r)
            city_causes[city][cause].append(float(r["realized_pnl"]))

        now = datetime.now(timezone.utc).isoformat()
        conn.execute("DELETE FROM loss_autopsy")

        for city, causes in city_causes.items():
            total_losses = sum(len(v) for v in causes.values())
            if total_losses < 3:
                continue
            for cause, pnls in causes.items():
                pct = len(pnls) / total_losses
                conn.execute(
                    """INSERT INTO loss_autopsy
                       (city, root_cause, n_losses, total_loss, pct_of_city_losses, computed_at)
                       VALUES (?,?,?,?,?,?)""",
                    (city, cause, len(pnls), sum(pnls), round(pct, 3), now),
                )

                if cause == "thin_edge" and pct > 0.40 and len(pnls) >= 5:
                    avg_losing_edge = conn.execute(
                        """SELECT AVG(edge_at_entry) FROM positions
                           WHERE city=? AND status='LOST' AND edge_at_entry IS NOT NULL
                             AND (source_env IN ('paper', 'live') OR source_env IS NULL)
                             AND NOT EXISTS (
                                 SELECT 1 FROM sidecar_stages ss
                                 WHERE ss.name = positions.strategy_name
                                   AND ss.quarantine_start_at IS NOT NULL
                                   AND positions.opened_at < ss.quarantine_start_at
                             )""",
                        (city,),
                    ).fetchone()
                    if avg_losing_edge and avg_losing_edge[0]:
                        new_min = round(float(avg_losing_edge[0]) * 1.3, 3)
                        conn.execute(
                            """UPDATE city_performance
                               SET recommended_min_edge = MAX(COALESCE(recommended_min_edge, 0), ?)
                               WHERE city = ?""",
                            (new_min, city),
                        )

        conn.commit()
    except Exception as e:
        log.debug("compute_loss_autopsy failed: %s", e)


def _classify_loss_cause(pos) -> str:
    """Classify a lost trade by its most likely root cause."""
    spread = pos["model_spread_f"] or 0
    lead = pos["lead_hours_at_entry"] or 48
    edge = pos["edge_at_entry"] or 0
    exit_r = (pos["exit_reason"] or "").lower()
    hold = pos["hold_time_hours"] or 0

    if "stale" in exit_r:
        return "stale_data"
    if spread > 5.0:
        return "model_disagreement"
    if lead > 60:
        return "too_far_out"
    if lead < 6:
        return "too_close"
    if edge < 0.05:
        return "thin_edge"
    if "reversal" in exit_r:
        return "forecast_reversed"
    if hold > 36:
        return "held_too_long"
    return "other"


# ---------------------------------------------------------------------------
# 8. City correlation matrix — data-driven VaR inputs (city_correlations table)
# ---------------------------------------------------------------------------

def compute_correlation_matrix(conn) -> None:
    """Compute pairwise city temperature correlations from settlement_cache."""
    import math
    from collections import defaultdict

    # Load settlement data: city -> {date -> actual_high_f}
    rows = conn.execute(
        "SELECT city, target_date, actual_high_f FROM settlement_cache WHERE actual_high_f IS NOT NULL"
    ).fetchall()

    city_data: dict = defaultdict(dict)
    for city, date, temp in rows:
        city_data[city][date] = temp

    cities = sorted(city_data.keys())
    if len(cities) < 2:
        return

    # Ensure table exists
    conn.execute("""
        CREATE TABLE IF NOT EXISTS city_correlations (
            city_a TEXT NOT NULL,
            city_b TEXT NOT NULL,
            correlation REAL NOT NULL,
            n_obs INTEGER NOT NULL,
            computed_at TEXT NOT NULL,
            PRIMARY KEY (city_a, city_b)
        )
    """)

    now = datetime.now(timezone.utc).isoformat()

    for i, city_a in enumerate(cities):
        for city_b in cities[i+1:]:
            # Find shared dates
            shared = sorted(set(city_data[city_a]) & set(city_data[city_b]))
            n = len(shared)
            if n < 10:
                continue

            xs = [city_data[city_a][d] for d in shared]
            ys = [city_data[city_b][d] for d in shared]

            # Pearson correlation
            mean_x = sum(xs) / n
            mean_y = sum(ys) / n
            num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
            den_x = math.sqrt(sum((x - mean_x) ** 2 for x in xs))
            den_y = math.sqrt(sum((y - mean_y) ** 2 for y in ys))

            if den_x == 0 or den_y == 0:
                continue

            corr = num / (den_x * den_y)
            corr = max(-1.0, min(1.0, corr))

            conn.execute(
                """INSERT OR REPLACE INTO city_correlations
                   (city_a, city_b, correlation, n_obs, computed_at)
                   VALUES (?,?,?,?,?)""",
                (city_a, city_b, corr, n, now)
            )

    conn.commit()
    log.info("compute_correlation_matrix: updated %d city pairs", len(cities) * (len(cities)-1) // 2)


# ---------------------------------------------------------------------------
# 9. Edge decay model — fit exponential decay from paper_trade_snapshots
# ---------------------------------------------------------------------------

def compute_edge_decay(conn, source_env: str = 'paper') -> None:
    """Fit exponential edge decay model from paper_trade_snapshots."""
    import math
    from collections import defaultdict

    # Load snapshot data
    rows = conn.execute(
        """SELECT position_id, hold_hours, edge
           FROM paper_trade_snapshots
           WHERE edge IS NOT NULL AND hold_hours IS NOT NULL AND hold_hours >= 0"""
    ).fetchall()

    if not rows:
        log.debug("compute_edge_decay: no snapshot data")
        return

    # Group by hold_hours bucket (0-6, 6-12, 12-24, 24-48, 48+)
    buckets = {"0-6": [], "6-12": [], "12-24": [], "24-48": [], "48+": []}

    for pos_id, hold_hours, edge in rows:
        h = float(hold_hours)
        e = float(edge)
        if h < 6:
            buckets["0-6"].append((h, e))
        elif h < 12:
            buckets["6-12"].append((h, e))
        elif h < 24:
            buckets["12-24"].append((h, e))
        elif h < 48:
            buckets["24-48"].append((h, e))
        else:
            buckets["48+"].append((h, e))

    # Fit global exponential: edge(t) = edge_0 * exp(-alpha * t)
    # Using log-linear regression: ln(edge) = ln(edge_0) - alpha * t
    all_points = [(h, e) for pts in buckets.values() for h, e in pts if e > 0]

    if len(all_points) < 5:
        log.debug("compute_edge_decay: insufficient positive-edge data points (%d)", len(all_points))
        return

    # Simple linear regression on log(edge) vs hours
    log_edges = [(h, math.log(e)) for h, e in all_points]
    n = len(log_edges)
    mean_h = sum(h for h, _ in log_edges) / n
    mean_le = sum(le for _, le in log_edges) / n
    num = sum((h - mean_h) * (le - mean_le) for h, le in log_edges)
    den = sum((h - mean_h) ** 2 for h, _ in log_edges)

    if den == 0:
        return

    alpha = -num / den  # decay rate (positive = decaying)
    log_edge_0 = mean_le + alpha * mean_h
    edge_0 = math.exp(log_edge_0)

    # optimal_exit_hours = when edge crosses min_edge threshold
    # Use 0.02 as minimum viable edge
    min_edge = 0.02
    if alpha > 0 and edge_0 > min_edge:
        optimal_exit_hours = math.log(edge_0 / min_edge) / alpha
    else:
        optimal_exit_hours = 48.0

    # Ensure table exists
    conn.execute("""
        CREATE TABLE IF NOT EXISTS edge_decay_params (
            lead_bucket TEXT PRIMARY KEY,
            alpha REAL NOT NULL,
            edge_0 REAL NOT NULL,
            optimal_exit_hours REAL NOT NULL,
            n_obs INTEGER NOT NULL,
            computed_at TEXT NOT NULL
        )
    """)

    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT OR REPLACE INTO edge_decay_params
           (lead_bucket, alpha, edge_0, optimal_exit_hours, n_obs, computed_at)
           VALUES (?,?,?,?,?,?)""",
        ("global", alpha, edge_0, optimal_exit_hours, n, now)
    )
    conn.commit()
    log.info("compute_edge_decay: alpha=%.4f edge_0=%.4f optimal_exit=%.1fh (n=%d)",
             alpha, edge_0, optimal_exit_hours, n)


# ---------------------------------------------------------------------------
# 8. Post-trade entry verification
# ---------------------------------------------------------------------------

def verify_recent_entries(
    conn: sqlite3.Connection,
    forecasts: list,
    params: Any,
) -> list[dict[str, Any]]:
    """Check positions opened in the last 10 minutes against current forecasts.

    If current_edge < 50% of entry_edge, log a 'stale' flag.
    Returns list of flagged entries (for logging). Never raises.
    """
    flagged: list[dict[str, Any]] = []
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        rows = conn.execute(
            """SELECT id, city, target_date, market_type, high_f, low_f,
                      side, entry_price, edge_at_entry
               FROM positions
               WHERE status = 'OPENED'
                 AND opened_at > ?
                 AND edge_at_entry IS NOT NULL""",
            (cutoff,),
        ).fetchall()
        if not rows:
            return []

        from core.forecaster import compute_fair_value
        now = datetime.now(timezone.utc).isoformat()

        for pos in rows:
            try:
                _city = pos["city"]
                _td = pos["target_date"]
                _mt = pos["market_type"] or "above"
                _hf = pos["high_f"]
                _lf = pos["low_f"]
                _side = pos["side"]
                _ep = float(pos["entry_price"] or 0)
                _entry_edge = float(pos["edge_at_entry"] or 0)

                if _entry_edge <= 0:
                    continue

                fv, _, _, n = compute_fair_value(
                    forecasts, _city, _td, _mt, _hf, _lf, params, conn=conn
                )
                if fv is None or n == 0:
                    continue

                # Compute current edge (side-adjusted)
                if _side == "YES":
                    current_edge = fv - _ep
                else:
                    current_edge = (1.0 - fv) - (1.0 - _ep)

                ratio = current_edge / _entry_edge if _entry_edge > 0 else 0.0

                if ratio < 0.5:
                    conn.execute(
                        """INSERT INTO entry_verification
                           (position_id, city, target_date, edge_at_entry,
                            current_edge, edge_ratio, flag, verified_at)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (pos["id"], _city, _td, _entry_edge,
                         current_edge, ratio, "stale", now),
                    )
                    flagged.append({
                        "position_id": pos["id"],
                        "city": _city,
                        "edge_at_entry": _entry_edge,
                        "current_edge": current_edge,
                        "ratio": ratio,
                    })
            except Exception:
                continue

        if flagged:
            conn.commit()
            log.warning("[verify_recent_entries] %d stale entries flagged", len(flagged))
    except Exception as e:
        log.debug("verify_recent_entries failed: %s", e)
    return flagged


def collect_forecast_residuals(conn: sqlite3.Connection, source_env: str = 'paper') -> None:
    """Compute and persist forecast residuals for settled (city, target_date) pairs.

    LIMIT is applied to distinct settlements, not individual forecast rows.
    Consensus is computed from ALL forecasts per city/date.
    Lead bucket is derived from publish_time > run_id > fetched_at > 'medium'.
    Never raises.
    """
    from datetime import datetime as _dt, timezone as _tz, date as _date
    from research.bias_correction import _season as _get_season
    from core.forecaster import lead_bucket_from_hours

    try:
        # Query distinct settled (city, target_date) pairs not yet fully processed
        pending = conn.execute("""
            SELECT DISTINCT s.city, s.target_date
            FROM settlement_cache s
            WHERE s.actual_high_f IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM forecasts f
                  WHERE f.city = s.city AND f.target_date = s.target_date
                    AND f.predicted_high_f IS NOT NULL
                    AND f.id NOT IN (SELECT forecast_id FROM forecast_residuals)
                    AND (f.source_env IN ('paper', 'live') OR f.source_env IS NULL)
              )
            LIMIT 200
        """).fetchall()

        now = _dt.now(_tz.utc).isoformat()

        for row in pending:
            city, target_date = row[0], row[1]
            try:
                actual_f = conn.execute(
                    "SELECT actual_high_f FROM settlement_cache WHERE city=? AND target_date=?",
                    (city, target_date),
                ).fetchone()
                if actual_f is None:
                    continue
                actual_f = float(actual_f[0])

                # Consensus from ALL forecasts for this city/date
                consensus_row = conn.execute(
                    "SELECT AVG(predicted_high_f) FROM forecasts "
                    "WHERE city=? AND target_date=? AND predicted_high_f IS NOT NULL",
                    (city, target_date),
                ).fetchone()
                consensus_f = float(consensus_row[0]) if consensus_row and consensus_row[0] is not None else None

                season = _get_season(target_date)

                # Forecasts not already in forecast_residuals
                fc_rows = conn.execute(
                    """SELECT f.id, f.model_name, f.predicted_high_f,
                              f.publish_time, f.run_id, f.fetched_at, f.source_env
                       FROM forecasts f
                       WHERE f.city=? AND f.target_date=?
                         AND f.predicted_high_f IS NOT NULL
                         AND (f.source_env IN ('paper', 'live') OR f.source_env IS NULL)
                         AND f.id NOT IN (SELECT forecast_id FROM forecast_residuals)
                         AND f.id = (
                             SELECT f2.id FROM forecasts f2
                             WHERE f2.city = f.city
                               AND f2.target_date = f.target_date
                               AND f2.model_name = f.model_name
                               AND f2.predicted_high_f IS NOT NULL
                               AND (f2.source_env IN ('paper', 'live') OR f2.source_env IS NULL)
                             ORDER BY f2.fetched_at DESC LIMIT 1
                         )""",
                    (city, target_date),
                ).fetchall()

                for fc in fc_rows:
                    fc_id = fc[0]
                    model_name = fc[1]
                    predicted_f = float(fc[2])
                    publish_time = fc[3]
                    run_id = fc[4]
                    fetched_at = fc[5]
                    fc_source_env = fc[6] if len(fc) > 6 else source_env

                    # Derive lead bucket
                    lead_bucket = "medium"
                    try:
                        target_dt = _dt.fromisoformat(target_date + "T00:00:00+00:00")
                        ref_time = None
                        if publish_time:
                            try:
                                ref_time = _dt.fromisoformat(publish_time)
                            except ValueError:
                                pass
                        if ref_time is None and run_id and len(run_id) >= 10:
                            try:
                                # run_id = YYYYMMDDCC (CC = 00/06/12/18)
                                yr = int(run_id[:4])
                                mo = int(run_id[4:6])
                                dy = int(run_id[6:8])
                                hr = int(run_id[8:10])
                                ref_time = _dt(yr, mo, dy, hr, tzinfo=_tz.utc)
                            except (ValueError, IndexError):
                                pass
                        if ref_time is None and fetched_at:
                            try:
                                ref_time = _dt.fromisoformat(fetched_at)
                            except ValueError:
                                pass
                        if ref_time is not None:
                            lead_hours = (target_dt - ref_time).total_seconds() / 3600.0
                            lead_bucket = lead_bucket_from_hours(lead_hours)
                    except Exception as _exc:
                        log.debug("swallowed exception: %s", _exc)

                    residual_f = predicted_f - actual_f
                    abs_residual_f = abs(residual_f)

                    conn.execute(
                        """INSERT OR IGNORE INTO forecast_residuals
                           (forecast_id, city, target_date, model_name, lead_bucket, season,
                            predicted_f, actual_f, residual_f, abs_residual_f, consensus_f,
                            recorded_at, source_env)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (fc_id, city, target_date, model_name, lead_bucket, season,
                         predicted_f, actual_f, residual_f, abs_residual_f, consensus_f,
                         now, fc_source_env),
                    )
            except Exception:
                continue

        conn.commit()
    except Exception as _exc:
        log.debug("swallowed exception: %s", _exc)
