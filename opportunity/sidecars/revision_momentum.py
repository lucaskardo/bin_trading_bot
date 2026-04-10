"""
RevisionMomentumSidecar — detects persistent forecast revision patterns.

For each (city, target_date), loads forecast history from the DB sorted by
fetched_at. Computes:
  - revision_velocity:      °F/hour over last 3 updates
  - revision_acceleration:  change in velocity between updates
  - revision_persistence:   consecutive same-direction count
  - cross_model_confirmation: fraction of models moving same way
  - market_gap:             fair_value - market_price

Signal when:
  - persistence >= 2 (consecutive same-direction revisions)
  - abs(velocity) > median_velocity across all city/date pairs
  - market_gap > 0.03
  - freshness < 120 min (last forecast is recent)
"""
from __future__ import annotations

import logging
import math
import statistics
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from typing import Any

from opportunity.types import (
    CycleSnapshot, Opportunity, OpportunitySidecar, StrategyStage,
)

log = logging.getLogger(__name__)


def _key_for_cycle(ts: str) -> str:
    """Return the timestamp key used for cross-model lookup."""
    return ts


_MIN_PERSISTENCE = 2
_MIN_MARKET_GAP = 0.03
_MAX_FRESHNESS_MINUTES = 120
_MIN_FORECASTS_FOR_HISTORY = 3    # need at least 3 to compute velocity + acceleration


class RevisionMomentumSidecar(OpportunitySidecar):
    """
    Detects forecast revision momentum that the market hasn't priced in yet.
    """

    @property
    def name(self) -> str:
        return "revision_momentum"

    @property
    def stage(self) -> StrategyStage:
        return StrategyStage.SHADOW

    def generate_opportunities(self, snapshot: CycleSnapshot) -> list[Opportunity]:
        try:
            return self._generate(snapshot)
        except Exception as exc:
            log.warning("[RevisionMomentumSidecar] error: %s", exc)
            return []

    def _generate(self, snapshot: CycleSnapshot) -> list[Opportunity]:
        conn = snapshot.conn
        if conn is None:
            return []

        # Load forecast history for all relevant (city, date) pairs
        # Each pair in snapshot.markets is a candidate
        city_dates = {
            (m.get("city", ""), m.get("target_date", ""))
            for m in snapshot.markets
            if m.get("city") and m.get("target_date")
        }
        if not city_dates:
            return []

        # Compute revision signals for each city/date
        all_velocities: list[float] = []
        signals_raw: list[dict] = []

        for city, date in city_dates:
            history = self._load_history(conn, city, date)
            if len(history) < _MIN_FORECASTS_FOR_HISTORY:
                continue
            signal = self._compute_revision_signal(history)
            if signal is None:
                continue
            all_velocities.append(abs(signal["velocity"]))
            signals_raw.append({"city": city, "date": date, **signal})

        if not all_velocities or not signals_raw:
            return []

        # Velocity threshold: median of all cities, but floored at _MIN_ABS_VELOCITY
        # so that a single-city snapshot can still fire on meaningful revisions.
        _MIN_ABS_VELOCITY = 0.3  # °F/hr — minimum meaningful revision velocity
        raw_median = statistics.median(all_velocities) if all_velocities else 0.0
        median_vel = min(raw_median, _MIN_ABS_VELOCITY)

        opps: list[Opportunity] = []
        for sig_data in signals_raw:
            city = sig_data["city"]
            date = sig_data["date"]
            velocity = sig_data["velocity"]
            persistence = sig_data["persistence"]
            freshness_minutes = sig_data["freshness_minutes"]
            cross_model_confirmation = sig_data["cross_model_confirmation"]

            # Find the matching market
            mkt = next(
                (m for m in snapshot.markets
                 if m.get("city") == city and m.get("target_date") == date),
                None,
            )
            if mkt is None:
                continue

            market_price = float(mkt.get("market_price") or 0.5)

            # Compute market_gap = fair_value - market_price.
            # Prefer snapshot.forecasts if populated; fall back to DB history.
            try:
                from core.forecaster import compute_fair_value
                from shared.types import ModelForecast

                fc_source = snapshot.forecasts
                if not fc_source:
                    # Use latest DB forecasts for this city/date
                    fc_source = self._load_latest_forecasts_as_objects(conn, city, date)

                fv_result = compute_fair_value(
                    fc_source, city, date,
                    mkt.get("market_type", "above"),
                    mkt.get("high_f"), mkt.get("low_f"),
                    snapshot.params, conn=conn,
                )
                fv = fv_result[0] if isinstance(fv_result, tuple) else fv_result
                market_gap = (fv - market_price) if fv is not None else 0.0
            except Exception:
                market_gap = 0.0

            # Filter criteria
            if persistence < _MIN_PERSISTENCE:
                continue
            if abs(velocity) <= median_vel:
                continue
            if abs(market_gap) < _MIN_MARKET_GAP:
                continue
            if freshness_minutes > _MAX_FRESHNESS_MINUTES:
                continue

            # Direction: positive market_gap (fv > price) → YES
            side = "YES" if market_gap > 0 else "NO"
            edge = abs(market_gap) - _MIN_MARKET_GAP  # excess above threshold

            opps.append(Opportunity(
                source=self.name,
                market_id=mkt.get("id", ""),
                ticker=mkt.get("ticker", ""),
                city=city,
                target_date=date,
                market_type=mkt.get("market_type", "above"),
                high_f=mkt.get("high_f"),
                low_f=mkt.get("low_f"),
                side=side,
                market_price=market_price,
                predicted_fair_value=market_price + market_gap,
                predicted_edge=max(0.0, edge),
                confidence=min(1.0, cross_model_confirmation),
                epistemic_uncertainty=0.05,
                aleatoric_uncertainty=0.04,
                reason_code="revision_momentum",
                supporting_features={
                    "velocity": velocity,
                    "persistence": persistence,
                    "freshness_minutes": freshness_minutes,
                    "cross_model_confirmation": cross_model_confirmation,
                    "market_gap": market_gap,
                },
            ))

        return opps

    def _load_history(self, conn: Any, city: str, date: str) -> list[dict]:
        """Load forecast history for (city, date) sorted by fetched_at.

        Groups by run_id (or fetched_at if run_id missing) so multiple models
        in the same forecast cycle are treated as one snapshot.
        """
        try:
            rows = conn.execute(
                """SELECT model_name, predicted_high_f, fetched_at,
                          COALESCE(run_id, fetched_at) as cycle_key
                   FROM forecasts
                   WHERE city=? AND target_date=?
                   AND predicted_high_f IS NOT NULL
                   ORDER BY fetched_at ASC""",
                (city, date),
            ).fetchall()
            return [
                {"model": r[0], "temp": r[1], "fetched_at": r[2], "cycle_key": r[3]}
                for r in rows
            ]
        except Exception:
            return []

    def _compute_revision_signal(self, history: list[dict]) -> dict | None:
        """
        Compute revision metrics from forecast history.

        Groups forecasts into model-run cycles (by cycle_key = run_id or fetched_at),
        computes consensus temp per cycle, then derives velocity and persistence.
        """
        # Group by cycle_key (run_id), computing consensus temp per run
        buckets: dict[str, list] = defaultdict(list)
        for entry in history:
            buckets[entry["cycle_key"]].append(entry)

        # Get the representative fetched_at per cycle (max of that cycle's timestamps)
        cycle_items: list[tuple[str, float, list[float]]] = []
        for cycle_key, entries in buckets.items():
            temps = [e["temp"] for e in entries]
            consensus = statistics.mean(temps)
            # Use the latest fetched_at within the cycle
            latest_ts = max(e["fetched_at"] for e in entries)
            cycle_items.append((latest_ts, consensus, temps))

        # Sort cycles by time
        cycle_items.sort(key=lambda x: x[0])

        if len(cycle_items) < _MIN_FORECASTS_FOR_HISTORY:
            return None

        snapshots: list[tuple[datetime, float, list[float]]] = []
        for ts, consensus, temps in cycle_items:
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                snapshots.append((dt, consensus, temps))
            except Exception:
                continue

        if len(snapshots) < _MIN_FORECASTS_FOR_HISTORY:
            return None

        # Compute velocity over last 3 snapshots
        last3 = snapshots[-3:]
        dt0 = last3[0][0]
        dt2 = last3[-1][0]
        hours = max((dt2 - dt0).total_seconds() / 3600, 1e-6)
        temp0 = last3[0][1]
        temp2 = last3[-1][1]
        velocity = (temp2 - temp0) / hours  # °F/hour

        # Revision persistence: count consecutive same-direction changes
        deltas = [snapshots[i + 1][1] - snapshots[i][1] for i in range(len(snapshots) - 1)]
        persistence = 1
        for i in range(len(deltas) - 1, 0, -1):
            if (deltas[i] > 0) == (deltas[i - 1] > 0) and abs(deltas[i]) > 0.01:
                persistence += 1
            else:
                break

        # Cross-model confirmation: fraction of models in last 2 cycles moving same way
        if len(cycle_items) >= 2:
            prev_cycle_key = _key_for_cycle(cycle_items[-2][0])
            curr_cycle_key = _key_for_cycle(cycle_items[-1][0])
            prev_temps_by_model: dict[str, float] = {}
            curr_temps_by_model: dict[str, float] = {}
            for entry in history:
                if entry["fetched_at"] == prev_cycle_key:
                    prev_temps_by_model[entry["model"]] = entry["temp"]
                if entry["fetched_at"] == curr_cycle_key:
                    curr_temps_by_model[entry["model"]] = entry["temp"]

            direction = velocity > 0
            confirming = 0
            total = 0
            for model, curr_t in curr_temps_by_model.items():
                prev_t = prev_temps_by_model.get(model)
                if prev_t is not None:
                    total += 1
                    if (curr_t > prev_t) == direction:
                        confirming += 1
            cross_model = confirming / total if total > 0 else 0.5
        else:
            cross_model = 0.5

        # Freshness: minutes since last forecast
        try:
            last_dt = snapshots[-1][0]
            now_utc = datetime.now(timezone.utc)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            freshness_minutes = (now_utc - last_dt).total_seconds() / 60.0
        except Exception:
            freshness_minutes = 999.0

        return {
            "velocity": velocity,
            "persistence": persistence,
            "freshness_minutes": freshness_minutes,
            "cross_model_confirmation": cross_model,
        }

    def _load_latest_forecasts_as_objects(self, conn: Any, city: str, date: str) -> list:
        """Load the latest forecast rows from DB as ModelForecast objects."""
        try:
            from shared.types import ModelForecast
            # Get the most recent fetched_at per model
            rows = conn.execute(
                """SELECT model_name, predicted_high_f, fetched_at
                   FROM forecasts
                   WHERE city=? AND target_date=?
                   AND predicted_high_f IS NOT NULL
                   GROUP BY model_name
                   HAVING fetched_at = MAX(fetched_at)""",
                (city, date),
            ).fetchall()
            return [
                ModelForecast(
                    city=city,
                    target_date=date,
                    model_name=r[0],
                    predicted_high_f=r[1],
                )
                for r in rows
            ]
        except Exception:
            return []

    def compute_market_gap(
        self,
        snapshot: CycleSnapshot,
        city: str,
        date: str,
        market_price: float,
    ) -> float:
        """Compute fair_value - market_price. Used externally for testing."""
        conn = snapshot.conn
        if conn is None:
            return 0.0
        try:
            from core.forecaster import compute_fair_value
            mkt = next(
                (m for m in snapshot.markets
                 if m.get("city") == city and m.get("target_date") == date),
                None,
            )
            if mkt is None:
                return 0.0
            result = compute_fair_value(
                snapshot.forecasts, city, date,
                mkt.get("market_type", "above"),
                mkt.get("high_f"), mkt.get("low_f"),
                snapshot.params, conn=conn,
            )
            fv = result[0] if isinstance(result, tuple) else result
            if fv is None:
                return 0.0
            return fv - market_price
        except Exception:
            return 0.0
