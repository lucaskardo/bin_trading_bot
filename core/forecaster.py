"""
Phase 3.3 — Core forecasting utilities.

temperature_scale(): Platt scaling to sharpen or smooth probability estimates.
  T < 1 → sharpens (more confident)
  T = 1 → identity (no change)
  T > 1 → smooths (more uncertain)

The optimal T is found by the calibrator's walk-forward optimizer.
"""

from __future__ import annotations

import math
from typing import Any, Optional


def temperature_scale(prob_raw: float, T: float) -> float:
    """
    Apply temperature (Platt) scaling to a raw probability.

    Args:
        prob_raw: Uncalibrated probability in (0, 1).
        T:        Temperature parameter. 1.0 = no change.

    Returns:
        Calibrated probability in (0, 1).
    """
    # Clamp input away from boundaries to avoid log(0)
    prob_raw = max(1e-6, min(1 - 1e-6, prob_raw))
    T = max(1e-4, T)

    logit = math.log(prob_raw / (1.0 - prob_raw))
    scaled_logit = logit / T
    # Clamp scaled_logit to avoid exp overflow → exact 0 or 1
    scaled_logit = max(-30.0, min(30.0, scaled_logit))
    result = 1.0 / (1.0 + math.exp(-scaled_logit))
    return max(1e-6, min(1.0 - 1e-6, result))


def prob_above_threshold(
    consensus_f: float,
    threshold_f: float,
    base_std_f: float,
    temp_T: float = 1.0,
) -> float:
    """
    P(actual_high > threshold_f) under N(consensus_f, base_std_f²),
    then calibrated with temperature scaling.

    Args:
        consensus_f:  Forecast consensus temperature.
        threshold_f:  Contract threshold (e.g. 75°F).
        base_std_f:   Forecast uncertainty std-dev in °F.
        temp_T:       Temperature scaling parameter.

    Returns:
        Calibrated probability in (0, 1).
    """
    if base_std_f <= 0:
        raw = 1.0 if consensus_f > threshold_f else 0.0
    else:
        z = (threshold_f - consensus_f) / (base_std_f * math.sqrt(2))
        raw = 0.5 * math.erfc(z)

    return temperature_scale(raw, temp_T)


def dynamic_std_f(
    city: str,
    target_date: str,
    model_spread: float,
    lead_hours: float,
    base_std_f: float,
    conn=None,
) -> float:
    """
    Compute dynamic forecast uncertainty (std-dev in °F).

    Adjusts base_std_f upward for:
      - High model spread (disagreement between models)
      - Long lead time (more uncertainty farther out)
      - Summer months in hot cities (higher temperature variance)

    Args:
        city:         City name (used for seasonal adjustment lookup).
        target_date:  ISO date string "YYYY-MM-DD".
        model_spread: Std-dev of model ensemble temperatures (°F).
        lead_hours:   Hours between now and target settlement.
        base_std_f:   Baseline std-dev from params.

    Returns:
        Adjusted std-dev in °F (always >= base_std_f).
    """
    std = base_std_f

    # Lead-time scaling: add 0.5°F per 24h of lead beyond 24h, capped at +3°F
    lead_days = max(0.0, (lead_hours - 24.0) / 24.0)
    std += min(3.0, lead_days * 0.5)

    # Model spread contribution: weight model disagreement into uncertainty
    # Add 30% of the model spread on top
    std += 0.3 * max(0.0, model_spread)

    # Seasonal boost for summer (Jun-Aug) — higher variance
    try:
        month = int(target_date[5:7])
        if 6 <= month <= 8:
            std *= 1.15
    except (ValueError, IndexError):
        pass

    # Seasonal scaling from climate_stats (temperature variability proxy)
    if conn is not None:
        try:
            from datetime import date as _date
            _month = int(target_date[5:7]) if len(target_date) >= 7 else _date.today().month
            cs_row = conn.execute(
                "SELECT std_high_f FROM climate_stats WHERE city = ? AND month = ?",
                (city, _month),
            ).fetchone()
            global_avg = conn.execute("SELECT AVG(std_high_f) FROM climate_stats").fetchone()
            if cs_row and global_avg and cs_row[0] and global_avg[0] and float(global_avg[0]) > 0:
                seasonal_factor = float(cs_row[0]) / float(global_avg[0])
                std *= max(0.7, min(1.5, seasonal_factor))
        except Exception as _exc:
            import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    return max(base_std_f, std)


def monte_carlo_prob(
    model_forecasts: list[float],
    market_type: str,
    high_f: float | None,
    low_f: float | None,
    sigma: float,
    n_samples: int = 2000,
    seed: int | None = None,
) -> float:
    """
    Estimate P(YES) via Monte Carlo sampling from the model ensemble.

    For each model forecast, draw n_samples/n_models samples from
    N(forecast, sigma²). Count samples satisfying the contract condition.
    Uses dynamic sigma (from dynamic_std_f) which already accounts for
    model spread, lead time, and season — no additional adjustments needed.

    Args:
        model_forecasts: List of raw (bias-corrected) model temperature forecasts.
        market_type:     "above" | "below" | "band".
        high_f:          Upper threshold (°F).
        low_f:           Lower threshold for band contracts (°F).
        sigma:           Per-model forecast std-dev (from dynamic_std_f).
        n_samples:       Total samples across all models.
        seed:            Random seed for reproducibility (None = random).

    Returns:
        Probability in [0.01, 0.99].
    """
    if not model_forecasts:
        return 0.5

    import random
    rng = random.Random(seed)
    n_models = len(model_forecasts)
    per_model = max(1, n_samples // n_models)

    hits = 0
    total = 0
    mtype = (market_type or "above").lower()

    for mu in model_forecasts:
        for _ in range(per_model):
            x = rng.gauss(mu, sigma)
            total += 1
            if mtype == "band":
                # Match analytic: P(low_f - 0.5 <= X <= high_f + 0.5)
                if low_f is not None and high_f is not None:
                    if (low_f - 0.5) <= x <= (high_f + 0.5):
                        hits += 1
            elif mtype == "below":
                # Match analytic: P(X <= high_f + 0.5)
                if high_f is not None and x <= (high_f + 0.5):
                    hits += 1
            else:  # above
                # Match analytic: P(X >= high_f - 0.5)
                if high_f is not None and x >= (high_f - 0.5):
                    hits += 1

    if total == 0:
        return 0.5
    prob = hits / total
    return max(0.01, min(0.99, prob))


def _compute_fair_value_for_market(
    consensus_f: float,
    market_type: str,
    high_f: "float | None",
    low_f: "float | None",
    std_f: float,
) -> "float | None":
    """
    Compute P(YES) for any market type using Gaussian CDF with ±0.5 rounding.

    above: P(X >= high_f - 0.5)
    below: P(X <= high_f + 0.5)
    band:  P(low_f - 0.5 <= X <= high_f + 0.5)
    """
    if std_f <= 0:
        return None

    def cdf(x: float) -> float:
        z = (x - consensus_f) / (std_f * math.sqrt(2))
        return 0.5 * (1.0 + math.erf(z))

    mtype = (market_type or "above").lower()

    if mtype == "band":
        if low_f is None or high_f is None:
            return None
        prob = cdf(high_f + 0.5) - cdf(low_f - 0.5)
    elif mtype == "below":
        if high_f is None:
            return None
        prob = cdf(high_f + 0.5)
    else:  # "above"
        if high_f is None:
            return None
        prob = 1.0 - cdf(high_f - 0.5)

    return max(0.01, min(0.99, prob))


def compute_fair_value(
    forecasts: list,
    city: str,
    target_date: str,
    market_type: str,
    high_f: "float | None",
    low_f: "float | None",
    params: Any,
    conn=None,
    use_mc: bool = True,
    as_of_time: "Optional[datetime]" = None,
    cutoff_date: "str | None" = None,
    bias_table: "dict | None" = None,
    fine_bias_table: "dict | None" = None,
    temp_metric: str = "high",
) -> "tuple[float | None, float, float, int]":
    """
    Single canonical fair value — used by entry, exit, lifecycle, calibration.

    Applies the full pipeline: bias correction, dynamic std, MC/analytic,
    temperature scaling.

    Args:
        as_of_time: Reference time for lead_hours calculation. None = datetime.now(utc).
                    Pass a specific timestamp for historical/backtest evaluation to
                    avoid future-data leakage.
        cutoff_date: If provided, only use bias/calibration data computed before this date.
                     Pass target_date for backtest to prevent leakage from future settlements.

    Returns:
        (fair_value, consensus_f, std_f, n_models)
        fair_value is None if no forecasts are available for city/date.
    """
    import statistics as _st
    from datetime import datetime, timezone as _tz

    relevant = [f for f in forecasts if f.city == city and f.target_date == target_date]
    if not relevant:
        return None, 0.0, getattr(params, "base_std_f", 5.0), 0

    # Per-city model exclusions: use data-driven from params when available,
    # fall back to hardcoded.
    _HARDCODED_EXCLUSIONS: dict[str, set[str]] = {
        "SZX": {"icon_seamless", "ICON"},   # ICON MAE 5.22°F — 4x worse than GFS
        "SF":  {"icon_seamless", "ICON"},   # ICON MAE 4.19°F — 3.4x worse than GFS
        "BUE": {"gfs_seamless", "GFS"},     # GFS MAE 3.77°F — 2.4x worse than ICON
        "LA":  {"ecmwf_ifs025", "ECMWF"},   # ECMWF MAE 7.31°F — 5.2x worse than avg
    }
    _dd = getattr(params, "data_driven_model_exclusions", {})
    _excluded = _dd.get(city) or _HARDCODED_EXCLUSIONS.get(city, set())
    if _excluded:
        relevant = [f for f in relevant if f.model_name not in _excluded]
        if not relevant:
            return None, 0.0, getattr(params, "base_std_f", 5.0), 0

    # Lead hours (for dynamic std)
    try:
        eod = datetime.fromisoformat(f"{target_date}T23:59:59+00:00")
        ref_time = as_of_time if as_of_time is not None else datetime.now(_tz.utc)
        lead_hours = max(0.0, (eod - ref_time).total_seconds() / 3600)
    except Exception:
        lead_hours = 48.0

    # Bias correction — use pre-cached tables if provided, otherwise query DB
    if bias_table is None and conn is not None:
        try:
            from research.bias_correction import learn_biases, learn_fine_biases
            bias_table = learn_biases(conn, cutoff_date=cutoff_date)
            fine_bias_table = learn_fine_biases(conn, cutoff_date=cutoff_date)
        except Exception as _exc:
            import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    # Select temperature metric: "low" uses predicted_low_f (daily low temp markets),
    # "high" (default) uses predicted_high_f (daily high temp markets).
    use_low = (temp_metric or "high").lower() == "low"
    if use_low:
        # Filter to forecasts that have a predicted low temperature
        relevant = [f for f in relevant if getattr(f, "predicted_low_f", None) is not None]
        if not relevant:
            return None, 0.0, getattr(params, "base_std_f", 5.0), 0

    if bias_table and not use_low:
        from research.bias_correction import apply_bias
        highs = [
            apply_bias(
                f.predicted_high_f, city, f.model_name, bias_table,
                fine_bias_table=fine_bias_table,
                target_date=target_date,
                lead_hours=lead_hours,
            )
            for f in relevant
        ]
    elif use_low:
        highs = [float(f.predicted_low_f) for f in relevant]
    else:
        highs = [f.predicted_high_f for f in relevant]

    # Accuracy-weighted consensus: use inverse-MAE weights when available.
    # Models with lower historical error get more influence.
    consensus_f = _weighted_consensus(highs, relevant, city, conn, target_date=target_date, lead_hours=lead_hours, params=params)
    agreement = _st.stdev(highs) if len(highs) > 1 else 0.0

    # Ensemble members are for daily max temp; only use them for high-temp markets
    ensemble_samples: list[float] = []
    if not use_low:
        for f, corrected_high in zip(relevant, highs):
            members = getattr(f, "ensemble_members_f", None) or []
            if not members:
                continue
            delta = corrected_high - float(f.predicted_high_f)
            ensemble_samples.extend([float(m) + delta for m in members])

    # When true ensemble members are available, use their empirical spread as the
    # uncertainty input and their rank probabilities as the primary fair value.
    if ensemble_samples:
        agreement = _st.stdev(ensemble_samples) if len(ensemble_samples) > 1 else agreement

    base_std = empirical_std_f(city, conn, fallback=getattr(params, "base_std_f", 5.0), target_date=target_date)
    std_f = dynamic_std_f(
        city=city,
        target_date=target_date,
        model_spread=agreement,
        lead_hours=lead_hours,
        base_std_f=base_std,
        conn=conn,
    )

    # Conformal width overlay: always compute for logging, only apply when flag or maturity gate is True.
    # Auto-promotes from shadow to active once short+medium lead buckets have >= 20 residuals each.
    try:
        from learning.conformal import ConformalPredictor, check_conformal_maturity
        from research.bias_correction import _season as _cs
        _cp = ConformalPredictor()
        _conformal_std = _cp.get_conformal_std(
            conn, city, _cs(target_date),
            lead_bucket_from_hours(lead_hours), fallback_std=std_f,
        )
        if _conformal_std is not None:
            _conformal_active = (
                getattr(params, 'use_conformal_overlay', False)
                or (conn is not None and check_conformal_maturity(conn))
            )
            if _conformal_active:
                std_f = max(std_f, _conformal_std)
            else:
                import logging as _logging
                _logging.getLogger(__name__).debug(
                    "conformal shadow: city=%s heuristic=%.2f conformal=%.2f",
                    city, std_f, _conformal_std,
                )
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    use_empirical = bool(ensemble_samples) and getattr(params, "use_empirical_ensemble", True)
    if use_empirical:
        fair_value = empirical_prob_for_market(ensemble_samples, market_type, high_f, low_f)
    elif use_mc and highs:
        fair_value = monte_carlo_prob(
            model_forecasts=highs,
            market_type=market_type,
            high_f=high_f,
            low_f=low_f,
            sigma=std_f,
            n_samples=getattr(params, "monte_carlo_samples", 2000),
        )
    else:
        fair_value = _compute_fair_value_for_market(consensus_f, market_type, high_f, low_f, std_f)
        if fair_value is None:
            return None, consensus_f, std_f, len(highs)

    # Temperature scaling — only for model-based probabilities, not empirical ensemble.
    # Empirical probs (from true GFS members) are already calibrated; re-scaling
    # them distorts the fair value.
    if not use_empirical:
        T = getattr(params, "temp_scaling_T", 1.0)
        if T != 1.0 and 0 < fair_value < 1:
            logit = math.log(fair_value / (1.0 - fair_value))
            fair_value = 1.0 / (1.0 + math.exp(-logit / T))

    fair_value += _segment_probability_adjustment(conn, market_type, lead_hours, agreement, city, cutoff_date=cutoff_date)

    # Climatological anomaly check: if consensus is >2 std from climate mean for
    # this city/month, flag it and dampen towards 0.5 by 10%.
    if conn is not None:
        try:
            from datetime import date as _date
            _month = int(target_date[5:7]) if len(target_date) >= 7 else _date.today().month
            _cs = conn.execute(
                "SELECT mean_high_f, std_high_f FROM climate_stats WHERE city = ? AND month = ?",
                (city, _month),
            ).fetchone()
            if _cs and _cs[0] is not None and _cs[1] is not None and float(_cs[1]) > 0:
                _z = abs(consensus_f - float(_cs[0])) / float(_cs[1])
                _anomaly_z = getattr(params, "anomaly_z_threshold", 2.0)
                _anomaly_dampen = getattr(params, "anomaly_dampen_factor", 0.10)
                if _z > _anomaly_z:
                    fair_value = fair_value + _anomaly_dampen * (0.5 - fair_value)
        except Exception as _exc:
            import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    return max(0.01, min(0.99, fair_value)), consensus_f, std_f, len(highs)


def empirical_prob_for_market(
    samples_f: list[float],
    market_type: str,
    high_f: float | None,
    low_f: float | None,
) -> float | None:
    """Empirical P(YES) from true ensemble-member temperatures when available."""
    if not samples_f:
        return None
    mtype = (market_type or "above").lower()
    hits = 0
    total = len(samples_f)
    for x in samples_f:
        if mtype == "band":
            if low_f is not None and high_f is not None and (low_f - 0.5) <= x <= (high_f + 0.5):
                hits += 1
        elif mtype == "below":
            if high_f is not None and x <= (high_f + 0.5):
                hits += 1
        else:
            if high_f is not None and x >= (high_f - 0.5):
                hits += 1
    return max(0.01, min(0.99, hits / total)) if total else None


def lead_bucket_from_hours(lead_hours: float) -> str:
    if lead_hours < 12:
        return "short"
    if lead_hours < 48:
        return "medium"
    return "long"


def regime_bucket(agreement: float, market_type: str = "above") -> str:
    mtype = (market_type or "above").lower()
    if agreement >= 5.0:
        prefix = "high_disagreement"
    elif agreement >= 3.0:
        prefix = "moderate_disagreement"
    else:
        prefix = "calm"
    return f"{prefix}:{mtype}"


def _segment_probability_adjustment(conn, market_type: str, lead_hours: float, agreement: float, city: str = "", cutoff_date: str | None = None) -> float:
    """Return the average stored calibration adjustment for this trade segment.

    Args:
        cutoff_date: If provided, only use calibration profiles computed before this date.
                     Prevents future-data leakage in backtest evaluation.
    """
    if conn is None:
        return 0.0
    try:
        segments = [
            ("market_type", (market_type or "above").lower()),
            ("lead_bucket", lead_bucket_from_hours(lead_hours)),
            ("regime", regime_bucket(agreement, market_type)),
            ("city", city),
        ]
        adjustments: list[float] = []
        for kind, value in segments:
            if cutoff_date:
                row = conn.execute(
                    """SELECT prob_adjustment FROM calibration_profiles
                       WHERE segment_kind = ? AND segment_value = ? AND computed_at < ?
                       ORDER BY computed_at DESC, id DESC LIMIT 1""",
                    (kind, value, cutoff_date),
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT prob_adjustment FROM calibration_profiles
                       WHERE segment_kind = ? AND segment_value = ?
                       ORDER BY computed_at DESC, id DESC LIMIT 1""",
                    (kind, value),
                ).fetchone()
            if row is not None and row[0] is not None:
                adjustments.append(float(row[0]))
        if not adjustments:
            return 0.0
        adj = sum(adjustments) / len(adjustments)
        return max(-0.15, min(0.15, adj))
    except Exception:
        return 0.0


def empirical_std_f(city: str, conn, fallback: float = 5.0, target_date: str | None = None) -> float:
    """
    Return empirical forecast std-dev for city based on historical settlement data.

    Tier 1: City-specific stdev from settlement_cache forecast errors (10+ settlements).
    Tier 2: City/month climatological std from climate_stats (10+ years of station data).
    Tier 3: Global stdev from all settlement_cache forecast errors.
    Tier 4: fallback parameter (default 5.0°F).

    Args:
        target_date: ISO date string used to determine month for Tier 2 lookup.
                     Fixes leakage: uses the trade's target month, not today's month.
    """
    if conn is None:
        return fallback

    try:
        row = conn.execute(
            """SELECT COUNT(*) AS cnt,
                      AVG((f.predicted_high_f - s.actual_high_f) * (f.predicted_high_f - s.actual_high_f)) AS var
               FROM forecasts f
               JOIN settlement_cache s
                 ON s.city = f.city AND s.target_date = f.target_date
               WHERE f.city = ?
                 AND f.predicted_high_f IS NOT NULL
                 AND s.actual_high_f IS NOT NULL
                 AND (f.source_env IN ('paper', 'live') OR f.source_env IS NULL)""",
            (city,),
        ).fetchone()

        if row and row[0] is not None and int(row[0]) >= 10 and row[1] is not None:
            import math as _math
            return max(1.0, _math.sqrt(float(row[1])))

        # Tier 2: backfilled forecast error stats (from forecast_error_stats table)
        try:
            import math as _math
            from datetime import date as _date
            if target_date and len(target_date) >= 7:
                current_month = int(target_date[5:7])
            else:
                current_month = _date.today().month
            fe_row = conn.execute(
                """SELECT AVG(std_error_f) FROM forecast_error_stats
                   WHERE city = ? AND month = ? AND std_error_f IS NOT NULL""",
                (city, current_month),
            ).fetchone()
            if fe_row and fe_row[0] is not None and float(fe_row[0]) > 0:
                return max(1.0, float(fe_row[0]))
        except Exception as _exc:
            import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

        # Tier 3: global fallback from all cities
        row2 = conn.execute(
            """SELECT COUNT(*) AS cnt,
                      AVG((f.predicted_high_f - s.actual_high_f) * (f.predicted_high_f - s.actual_high_f)) AS var
               FROM forecasts f
               JOIN settlement_cache s
                 ON s.city = f.city AND s.target_date = f.target_date
               WHERE f.predicted_high_f IS NOT NULL
                 AND s.actual_high_f IS NOT NULL
                 AND (f.source_env IN ('paper', 'live') OR f.source_env IS NULL)""",
        ).fetchone()

        if row2 and row2[0] is not None and int(row2[0]) >= 10 and row2[1] is not None:
            import math as _math
            return max(1.0, _math.sqrt(float(row2[1])))
    except Exception as _exc:
        import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    return fallback


def brier_score(predicted: float, outcome: float) -> float:
    """Brier score for a single prediction. outcome ∈ {0.0, 1.0}."""
    return (predicted - outcome) ** 2


def brier_decomposition(
    predictions: list[float],
    outcomes: list[float],
    n_bins: int = 10,
) -> dict[str, float]:
    """
    Brier score decomposition into reliability, resolution, and uncertainty.

    Uses proper binned decomposition: predictions are grouped into n_bins
    equal-width probability bins, then reliability and resolution are
    computed from per-bin statistics.

    Returns:
      {
        "brier":       overall Brier score,
        "reliability": calibration component (lower = better calibrated),
        "resolution":  resolution component (higher = more informative),
        "uncertainty": base rate uncertainty (irreducible),
        "brier_index": (1 - sqrt(brier)) * 100 — 0–100 skill score,
      }
    """
    if not predictions:
        return {"brier": 0.25, "reliability": 0.0, "resolution": 0.0,
                "uncertainty": 0.25, "brier_index": 0.0}

    n = len(predictions)
    briers = [brier_score(p, o) for p, o in zip(predictions, outcomes)]
    avg_brier = sum(briers) / n

    base_rate = sum(outcomes) / n
    uncertainty = base_rate * (1 - base_rate)

    # Binned decomposition
    bin_edges = [i / n_bins for i in range(n_bins + 1)]
    reliability = 0.0
    resolution = 0.0

    for b in range(n_bins):
        lo, hi = bin_edges[b], bin_edges[b + 1]
        # Assign predictions to bins; last bin includes upper edge
        indices = [
            i for i, p in enumerate(predictions)
            if (lo <= p < hi) or (b == n_bins - 1 and p == hi)
        ]
        nk = len(indices)
        if nk == 0:
            continue
        fk = sum(predictions[i] for i in indices) / nk   # mean predicted
        ok = sum(outcomes[i] for i in indices) / nk       # observed frequency
        reliability += nk * (fk - ok) ** 2
        resolution += nk * (ok - base_rate) ** 2

    reliability /= n
    resolution /= n

    brier_index = (1.0 - math.sqrt(max(0.0, avg_brier))) * 100.0

    return {
        "brier": avg_brier,
        "reliability": reliability,
        "resolution": resolution,
        "uncertainty": uncertainty,
        "brier_index": brier_index,
    }


def _weighted_consensus(
    highs: list[float],
    forecasts: list,
    city: str,
    conn=None,
    target_date: str | None = None,
    lead_hours: float | None = None,
    params=None,
) -> float:
    """
    Compute accuracy-weighted consensus from bias-corrected model highs.

    Tries contextual MSE weights (learning/contextual_weights) first.
    Falls back to inverse-MAE weighting, then unweighted mean.
    """
    import statistics as _st
    if len(highs) <= 1:
        return highs[0] if highs else 0.0

    if conn is None:
        return _st.mean(highs)

    # Try contextual MSE weights first.
    # Auto-promotes from shadow to active once short+medium lead buckets have >= 20 residuals each.
    if target_date is not None and lead_hours is not None:
        try:
            from learning.contextual_weights import get_contextual_weights, check_contextual_weight_maturity
            from research.bias_correction import _season as _cs
            from core.forecaster import lead_bucket_from_hours
            season = _cs(target_date)
            lb = lead_bucket_from_hours(lead_hours)
            ctx_weights = get_contextual_weights(conn, city, season, lb)
            if ctx_weights:
                weights = []
                for f, h in zip(forecasts, highs):
                    weights.append(ctx_weights.get(f.model_name, min(ctx_weights.values())))
                total_w = sum(weights)
                if total_w > 0:
                    ctx_result = sum(w * h for w, h in zip(weights, highs)) / total_w
                    _ctx_active = (
                        getattr(params, 'use_contextual_weights', False)
                        or check_contextual_weight_maturity(conn)
                    )
                    if _ctx_active:
                        return ctx_result
                    else:
                        import logging as _logging
                        _logging.getLogger(__name__).debug(
                            "contextual_weights shadow: city=%s ctx=%.2f inv_mae_pending",
                            city, ctx_result,
                        )
        except Exception as _exc:
            import logging as _logging_sw; _logging_sw.getLogger(__name__).debug("swallowed exception: %s", _exc)

    # Query per-model MAE for this city
    try:
        rows = conn.execute(
            """SELECT f.model_name,
                      AVG(ABS(f.predicted_high_f - s.actual_high_f)) AS mae
               FROM forecasts f
               JOIN settlement_cache s
                 ON s.city = f.city AND s.target_date = f.target_date
               WHERE f.city = ?
                 AND f.predicted_high_f IS NOT NULL
                 AND s.actual_high_f IS NOT NULL
                 AND (f.source_env IN ('paper', 'live') OR f.source_env IS NULL)
                 AND f.id = (SELECT MAX(f2.id) FROM forecasts f2
                             WHERE f2.city = f.city AND f2.target_date = f.target_date
                               AND f2.model_name = f.model_name
                               AND (f2.source_env IN ('paper','live') OR f2.source_env IS NULL))
               GROUP BY f.model_name
               HAVING COUNT(*) >= 5""",
            (city,),
        ).fetchall()

        mae_by_model = {r["model_name"]: max(0.1, float(r["mae"])) for r in rows}
    except Exception:
        return _st.mean(highs)

    if not mae_by_model:
        return _st.mean(highs)

    # Inverse-MAE weighting
    weights = []
    for f, h in zip(forecasts, highs):
        mae = mae_by_model.get(f.model_name)
        if mae is not None:
            weights.append(1.0 / mae)
        else:
            # Unknown model gets median weight
            median_w = sorted(1.0 / m for m in mae_by_model.values())[len(mae_by_model) // 2] if mae_by_model else 1.0
            weights.append(median_w)

    total_w = sum(weights)
    if total_w <= 0:
        return _st.mean(highs)

    return sum(w * h for w, h in zip(weights, highs)) / total_w


def ensemble_fraction_prob(
    members: list[float],
    threshold_f: float,
    direction: str,
) -> float | None:
    """
    Laplace-smoothed fraction of ensemble members satisfying the market condition.

    Uses ±0.5°F rounding boundary consistent with the analytic Gaussian model:
      - "above": count members where x >= threshold_f - 0.5
      - "below": count members where x <= threshold_f + 0.5

    Returns None when fewer than 10 members are provided (insufficient data).
    Laplace smoothing: (hits + 1) / (n + 2) — prevents exact 0 or 1.
    """
    if len(members) < 10:
        return None
    n = len(members)
    direction = (direction or "above").lower()
    if direction == "above":
        hits = sum(1 for x in members if x >= threshold_f - 0.5)
    else:  # below
        hits = sum(1 for x in members if x <= threshold_f + 0.5)
    return (hits + 1) / (n + 2)


def compute_forecast_confidence(
    consensus_f: float,
    threshold: float,
    std_f: float,
    n_models: int,
    lead_hours: float,
    city: str = "",
    ensemble_std_f: float | None = None,
    ensemble_disagree: float | None = None,
) -> float:
    """How confident are we in this fair_value estimate?

    Returns 0.0-1.0. Used to scale position size.
    High confidence = full Kelly. Low confidence = tiny position.

    Args:
        ensemble_std_f:    Std-dev of ensemble members (°F). Tight (<2°F) boosts
                           confidence; wide (>6°F) halves it. None = no adjustment.
        ensemble_disagree: Absolute disagreement between Gaussian probability and
                           ensemble fraction probability. >15% applies a penalty.
                           None = no penalty.
    """
    confidence = 1.0

    # 1. Bracket distance: farther from consensus = less reliable (tail estimate)
    bracket_dist = abs(threshold - consensus_f)
    z_score = bracket_dist / max(std_f, 1.0)
    if z_score > 3.0:
        confidence *= 0.05   # extreme tail — almost no skill
    elif z_score > 2.0:
        confidence *= 0.20
    elif z_score > 1.5:
        confidence *= 0.50
    elif z_score > 1.0:
        confidence *= 0.75

    # 2. Model count: more independent forecasts = higher confidence
    confidence *= min(n_models / 3.0, 1.0)

    # 3. Lead time: shorter lead = more accurate
    if lead_hours <= 12:
        confidence *= 1.0
    elif lead_hours <= 24:
        confidence *= 0.95
    elif lead_hours <= 48:
        confidence *= 0.85
    elif lead_hours <= 72:
        confidence *= 0.70
    else:
        confidence *= 0.50

    # 4. Ensemble spread: tight → boost, wide → halve
    if ensemble_std_f is not None:
        if ensemble_std_f < 2.0:
            confidence *= 1.20
        elif ensemble_std_f > 6.0:
            confidence *= 0.50

    # 5. Gaussian/ensemble disagreement: >15% → confidence penalty
    if ensemble_disagree is not None and ensemble_disagree > 0.15:
        confidence *= 0.85

    return max(0.01, min(1.0, confidence))
