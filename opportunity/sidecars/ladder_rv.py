"""
LadderRVSidecar — cross-threshold relative value for "above X°F" markets.

Groups markets by (city, target_date, market_type=above) and sorts by
high_f ascending. Then checks:

Check 1: Strict monotonicity — market_price must decrease as high_f increases
         (more extreme thresholds must be cheaper). Violation = free edge.
Check 2: Sigmoid curve fit — fits logistic function to the price ladder and
         flags the rung with highest absolute residual > 0.05.

Emits Opportunity with:
  - reason_code "ladder_violation" (monotonicity violated)
  - reason_code "ladder_curve_deviation" (outlier from sigmoid)
  - side: overpriced relative to curve/ladder → NO, underpriced → YES
"""
from __future__ import annotations

import logging
import math
from collections import defaultdict
from typing import Any

from opportunity.types import (
    CycleSnapshot, Opportunity, OpportunitySidecar, StrategyStage,
)

log = logging.getLogger(__name__)

_MIN_RESIDUAL = 0.05   # minimum residual to flag a curve deviation


def _sigmoid(x: float, k: float, mid: float) -> float:
    """Logistic function: 1 / (1 + exp(-k*(x-mid)))"""
    try:
        return 1.0 / (1.0 + math.exp(-k * (x - mid)))
    except OverflowError:
        return 0.0 if k * (x - mid) < 0 else 1.0


def _fit_sigmoid(xs: list[float], ys: list[float]) -> tuple[float, float] | None:
    """
    Fit logistic function to (xs, ys) using scipy.optimize.curve_fit.
    Returns (k, mid) or None on failure.
    """
    try:
        from scipy.optimize import curve_fit
        import numpy as np

        def logistic(x, k, mid):
            return 1.0 / (1.0 + np.exp(-k * (x - mid)))

        p0 = [0.1, float(xs[len(xs) // 2])]
        popt, _ = curve_fit(logistic, xs, ys, p0=p0, maxfev=2000)
        return float(popt[0]), float(popt[1])
    except Exception:
        return None


class LadderRVSidecar(OpportunitySidecar):
    """Detects relative value violations in the per-city price ladder."""

    @property
    def name(self) -> str:
        return "ladder_rv"

    @property
    def stage(self) -> StrategyStage:
        return StrategyStage.SHADOW

    def generate_opportunities(self, snapshot: CycleSnapshot) -> list[Opportunity]:
        try:
            return self._generate(snapshot)
        except Exception as exc:
            log.warning("[LadderRVSidecar] error: %s", exc)
            return []

    def _generate(self, snapshot: CycleSnapshot) -> list[Opportunity]:
        from datetime import date as _date
        from risk.guards import forecast_coverage_status as _fcs
        params = snapshot.params
        _horizon = getattr(params, "max_forecast_horizon_days", 16)
        _stale_hours = getattr(params, "stale_forecast_hours", 25.0)
        _today = _date.today()
        _max_date = (_today.replace(year=_today.year, month=_today.month, day=_today.day)
                     .__class__.fromordinal(_today.toordinal() + _horizon))

        # Group markets by (city, target_date) — only "above" type
        groups: dict[tuple, list[dict]] = defaultdict(list)
        for mkt in snapshot.markets:
            if mkt.get("market_type", "above") != "above":
                continue
            city = mkt.get("city", "")
            date = mkt.get("target_date", "")
            high_f = mkt.get("high_f")
            price = mkt.get("market_price")
            if not city or not date or high_f is None or price is None:
                continue
            # Gate: when forecasts are available this cycle, skip markets beyond the
            # forecast horizon or with no coverage. ladder_rv uses only market prices,
            # but positions it opens must be evaluable by lifecycle; far-future positions
            # get no_coverage_hold indefinitely. Gate only fires when forecasts are
            # present — if forecasts list is empty (API failure / test env), skip gate
            # so core market-structure detection still runs.
            if snapshot.forecasts:
                try:
                    _target_dt = _date.fromisoformat(date)
                    if _target_dt > _max_date:
                        log.debug(
                            "[LadderRV] skipping %s/%s: beyond %d-day horizon",
                            city, date, _horizon,
                        )
                        continue
                except (ValueError, TypeError):
                    continue
                if _fcs(snapshot.forecasts, city, date, _stale_hours) == "missing":
                    log.debug(
                        "[LadderRV] skipping %s/%s: no_forecast_coverage",
                        city, date,
                    )
                    continue
            groups[(city, date)].append(mkt)

        opps: list[Opportunity] = []
        for (city, date), mkts in groups.items():
            if len(mkts) < 2:
                continue  # need at least 2 rungs for comparison

            # Sort by threshold ascending
            ladder = sorted(mkts, key=lambda m: float(m["high_f"]))
            thresholds = [float(m["high_f"]) for m in ladder]
            prices = [float(m["market_price"]) for m in ladder]

            # Check 1: Monotonicity — prices must decrease as threshold increases
            for i in range(len(prices) - 1):
                if prices[i] <= prices[i + 1]:
                    # Violation: lower threshold is cheaper than higher threshold
                    # The arbitrage: P(T > lo) must be ≥ P(T > hi)
                    # mkt_lo underpriced (should cost at least prices[i+1])
                    # mkt_hi overpriced  (should cost at most prices[i])
                    mkt_lo = ladder[i]
                    mkt_hi = ladder[i + 1]
                    violation_edge = prices[i + 1] - prices[i]  # always > 0

                    # Buy YES on lower threshold (underpriced)
                    opps.append(self._make_opp(
                        mkt_lo, city, date, "YES",
                        predicted_fv=prices[i + 1],   # fair value ≥ hi price
                        market_price_for_edge=prices[i],
                        reason_code="ladder_violation",
                        supporting_features={"hi_threshold": thresholds[i + 1],
                                              "hi_price": prices[i + 1],
                                              "violation_edge": violation_edge},
                    ))
                    # Buy NO on higher threshold (overpriced)
                    opps.append(self._make_opp(
                        mkt_hi, city, date, "NO",
                        predicted_fv=1.0 - prices[i],   # NO fair value = 1 - lo_price
                        market_price_for_edge=1.0 - prices[i + 1],
                        reason_code="ladder_violation",
                        supporting_features={"lo_threshold": thresholds[i],
                                              "lo_price": prices[i],
                                              "violation_edge": violation_edge},
                    ))

            # Check 2: Sigmoid curve fit (only if ≥ 3 rungs)
            if len(ladder) < 3:
                continue
            params = _fit_sigmoid(thresholds, prices)
            if params is None:
                continue

            k, mid = params
            for mkt, th, px in zip(ladder, thresholds, prices):
                fitted = _sigmoid(th, k, mid)
                residual = px - fitted
                if abs(residual) > _MIN_RESIDUAL:
                    # Overpriced (positive residual) → NO; underpriced → YES
                    side = "NO" if residual > 0 else "YES"
                    if side == "NO":
                        # Market priced higher than fair → sell/NO
                        predicted_fv = 1.0 - fitted    # fair NO price
                        mpe = 1.0 - px                 # current NO market price
                    else:
                        predicted_fv = fitted           # fair YES price
                        mpe = px                        # current YES market price
                    opps.append(self._make_opp(
                        mkt, city, date, side,
                        predicted_fv=predicted_fv,
                        market_price_for_edge=mpe,
                        reason_code="ladder_curve_deviation",
                        supporting_features={"fitted": fitted, "residual": residual,
                                             "k": k, "mid": mid},
                    ))

        return opps

    def _make_opp(
        self,
        mkt: dict,
        city: str,
        date: str,
        side: str,
        predicted_fv: float,
        market_price_for_edge: float,
        reason_code: str,
        supporting_features: dict,
    ) -> Opportunity:
        edge = max(0.0, predicted_fv - market_price_for_edge)
        return Opportunity(
            source=self.name,
            market_id=mkt.get("id", ""),
            ticker=mkt.get("ticker", ""),
            city=city,
            target_date=date,
            market_type=mkt.get("market_type", "above"),
            high_f=mkt.get("high_f"),
            low_f=mkt.get("low_f"),
            side=side,
            market_price=float(mkt.get("market_price", 0.5)),
            predicted_fair_value=predicted_fv,
            predicted_edge=edge,
            confidence=0.7,
            epistemic_uncertainty=0.05,
            aleatoric_uncertainty=0.05,
            reason_code=reason_code,
            supporting_features=supporting_features,
        )
