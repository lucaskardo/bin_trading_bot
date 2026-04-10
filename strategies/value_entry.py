"""
Phase 1.2 — ValueEntry Strategy.

The primary live strategy: enters when executable_edge >= threshold and
manages positions with 4 exit rules.

Exit rules:
  1. Forecast reversal  — updated forecast flips edge below -0.05
  2. Convergence        — market price within 3% of fair value
  3. Stale forecast     — no new model run within stale_forecast_hours
  4. Pre-settlement     — < 4 hours to settlement with thin edge (< 0.03)
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timezone
from typing import Any, Optional

from core.forecaster import (
    dynamic_std_f,
    compute_fair_value,
    compute_forecast_confidence,
    ensemble_fraction_prob,
    _compute_fair_value_for_market,  # re-exported for backward compatibility
)
from execution.orderbook import OrderbookLevel, get_executable_price, get_exit_price
from learning.loops import apply_confidence_calibration
from risk.guards import is_forecast_stale as _is_forecast_stale_canonical, hours_to_settlement as _hours_to_settlement_canonical
from shared.params import Params, PARAMS
from shared.types import ModelForecast
from strategies.base import BaseStrategy, Signal


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _now_utc().isoformat()


def _build_consensus(
    forecasts: list[ModelForecast],
    city: str,
    target_date: str,
    bias_table: dict | None = None,
    fine_bias_table: dict | None = None,
    lead_hours: float = 48.0,
):
    """Return (consensus_f, agreement_std, model_highs, n_models) for a city/date."""
    relevant = [
        f for f in forecasts
        if f.city == city and f.target_date == target_date
    ]
    if not relevant:
        return None, None, [], 0

    if bias_table:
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
    else:
        highs = [f.predicted_high_f for f in relevant]

    consensus = statistics.mean(highs)
    agreement = statistics.stdev(highs) if len(highs) > 1 else 0.0
    return consensus, agreement, highs, len(highs)


CORE_CITIES = {
    # US cities
    "NYC", "CHI", "DAL", "ATL", "SEA", "MIA", "HOU", "LA", "AUS",
    "BOS", "DC", "DEN", "SF", "PHI", "PHX",
    # International
    "LON", "PAR",
    "SEO", "TYO", "HKG", "SHA", "TPE", "BEJ", "CQG", "SZX", "WUH",
    "TOR",
    "AKL", "WEL",
    "BUE", "SAO",
}

_CITY_MAE_PENALTY: dict[str, float] = {
    "NYC": 0.0, "LON": 0.0, "DAL": 0.0, "ATL": 0.0,
    "CHI": 0.01, "MIA": 0.01, "HOU": 0.01,
    "SEA": 0.02, "LA": 0.03,
    "SF": 0.02, "AUS": 0.02, "DEN": 0.02,
    # New cities — conservative default until we accumulate settlement data
    "BOS": 0.02, "DC": 0.02, "PHI": 0.02, "PHX": 0.02,
    "PAR": 0.02,
    "TYO": 0.03, "HKG": 0.03, "SHA": 0.03, "TPE": 0.03,
    "BEJ": 0.03, "CQG": 0.03, "SZX": 0.03, "WUH": 0.03,
    "TOR": 0.02,
    "AKL": 0.03, "WEL": 0.03,
    "BUE": 0.03, "SAO": 0.03,
}


class ValueEntryStrategy(BaseStrategy):
    """
    Enter positions where executable edge >= min_executable_edge.
    Exit on reversal, convergence, stale data, or pre-settlement.
    """

    name = "value_entry"
    is_live = True
    version = "1.0.0"

    def __init__(self, params: Params | None = None):
        self.last_rejection_counts: dict[str, int] = {}
        self._params = params  # optional stored params for method-level access

    def _city_mae_penalty(self, city: str, params: Params | None = None) -> float:
        """Return the city-specific MAE penalty scaled by params.city_mae_penalty_scale."""
        p = params or self._params or PARAMS
        return _CITY_MAE_PENALTY.get(city, p.city_mae_penalty_default) * p.city_mae_penalty_scale

    def generate_signals(
        self,
        markets: list[dict[str, Any]],
        forecasts: list[ModelForecast],
        params: Params = PARAMS,
        conn: Any = None,
        bias_table: dict | None = None,
        fine_bias_table: dict | None = None,
    ) -> list[Signal]:
        signals: list[Signal] = []
        _rej: dict[str, int] = {}

        # Build map of already-open tickers → max edge at entry (for pyramid logic)
        open_ticker_edges: dict[str, float] = {}
        if conn is not None:
            try:
                rows = conn.execute(
                    "SELECT ticker, edge_at_entry FROM positions WHERE status NOT IN "
                    "('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"
                ).fetchall()
                for r in rows:
                    tk = r["ticker"]
                    edge = float(r["edge_at_entry"] or 0.0)
                    open_ticker_edges[tk] = max(open_ticker_edges.get(tk, 0.0), edge)
            except Exception:
                pass

        # Precompute city min-edge recommendations (one query, O(1) lookups)
        _city_min_edges: dict[str, float] = {}
        if conn is not None:
            try:
                _cpe_rows = conn.execute(
                    "SELECT city, recommended_min_edge FROM city_performance "
                    "WHERE recommended_min_edge IS NOT NULL"
                ).fetchall()
                for _r in _cpe_rows:
                    _city_min_edges[_r["city"]] = float(_r["recommended_min_edge"])
            except Exception:
                pass

        for market in markets:
            ticker = market.get("ticker", "")
            city = market.get("city", "")
            target_date = market.get("target_date", "")
            market_price = market.get("market_price", 0.5)
            high_f = market.get("high_f")
            low_f = market.get("low_f")

            if not (ticker and city and target_date and high_f is not None):
                _rej["no_fields"] = _rej.get("no_fields", 0) + 1
                continue

            # Pyramid logic: allow re-entry only when edge has grown substantially
            _is_pyramid = ticker in open_ticker_edges
            _pyramid_min_edge = 0.0
            if _is_pyramid:
                _prior_edge = open_ticker_edges[ticker]
                # Require current edge >= 2× original AND above 12% absolute floor
                _pyramid_min_edge = max(_prior_edge * 2.0, 0.12)

            # Only trade liquid core cities
            if city not in CORE_CITIES:
                _rej["not_core_city"] = _rej.get("not_core_city", 0) + 1
                continue

            # Skip cities excluded due to underperformance
            if city in getattr(params, "underperforming_cities_exclude", set()):
                _rej["underperforming_city"] = _rej.get("underperforming_city", 0) + 1
                continue

            # Skip same-day markets if configured
            if getattr(params, "skip_same_day_markets", False):
                from datetime import date as _dt
                try:
                    if _dt.fromisoformat(target_date) == _dt.today():
                        _rej["same_day"] = _rej.get("same_day", 0) + 1
                        continue
                except ValueError:
                    pass

            # Skip if forecast is already half-stale at entry time — will cross stale threshold soon.
            # Only apply when forecasts exist for this city/date; absent forecasts are caught by
            # the no_fair_value gate below (which has better rejection attribution).
            _city_date_forecasts = [
                f for f in forecasts if f.city == city and f.target_date == target_date
            ]
            if _city_date_forecasts and _is_forecast_stale(
                forecasts, city, target_date, params.stale_forecast_hours / 2
            ):
                _rej["forecast_too_old_at_entry"] = _rej.get("forecast_too_old_at_entry", 0) + 1
                continue

            market_type = market.get("market_type", "above")
            temp_metric = market.get("temp_metric", "high")

            # ── Canonical fair-value pipeline ──────────────────────────
            # Uses the SAME compute_fair_value() as exits and lifecycle,
            # which includes: bias correction, empirical ensemble when
            # available, MC/analytic fallback, temperature scaling, and
            # segment probability adjustment.
            fair_value, consensus_f, std_f, n_models = compute_fair_value(
                forecasts, city, target_date, market_type, high_f, low_f,
                params, conn=conn, use_mc=getattr(params, "use_monte_carlo", True),
                bias_table=bias_table, fine_bias_table=fine_bias_table,
                temp_metric=temp_metric,
            )
            if fair_value is None or n_models == 0:
                _rej["no_fair_value"] = _rej.get("no_fair_value", 0) + 1
                continue

            # Recompute agreement from raw forecasts for downstream use
            relevant = [f for f in forecasts if f.city == city and f.target_date == target_date]
            model_highs = [f.predicted_high_f for f in relevant]
            agreement = statistics.stdev(model_highs) if len(model_highs) > 1 else 0.0

            # Collect all ensemble members across relevant forecasts
            ensemble_all_members: list[float] = []
            for _f in relevant:
                _members = _f.ensemble_members_f or []
                if _members:
                    ensemble_all_members.extend(float(m) for m in _members)

            # Item 1: ensemble std-dev for confidence scaling
            ensemble_std_f = (
                statistics.stdev(ensemble_all_members)
                if len(ensemble_all_members) > 1
                else None
            )

            # Item 2: ensemble fraction probability as shadow log
            ensemble_frac = ensemble_fraction_prob(
                ensemble_all_members, high_f, market_type
            ) if len(ensemble_all_members) >= 10 else None

            ensemble_disagree = (
                abs(fair_value - ensemble_frac)
                if ensemble_frac is not None and fair_value is not None
                else None
            )
            if ensemble_disagree is not None:
                print(
                    f"[shadow] {city}/{target_date} gaussian={fair_value:.3f} "
                    f"ensemble_frac={ensemble_frac:.3f} disagree={ensemble_disagree:.3f} "
                    f"ensemble_std={ensemble_std_f:.2f}°F"
                )

            # All filter thresholds come from params — see shared/params.py.
            # Paper mode overrides are applied in run_once() before calling generate_signals().
            _oi_min = params.min_open_interest
            _spread_max = params.max_spread
            _expensive_threshold = params.max_side_cost

            # Skip markets with insufficient open interest
            oi = market.get("open_interest", 0)
            if oi < _oi_min:
                _rej["low_open_interest"] = _rej.get("low_open_interest", 0) + 1
                continue

            # Skip markets with excessively wide spread
            spread = market.get("spread")
            if spread is not None and spread > _spread_max:
                _rej["wide_spread"] = _rej.get("wide_spread", 0) + 1
                continue

            # Skip brackets within bracket_distance_min_f of model consensus
            # (near-50% probability = noise, not real edge)
            _bracket_min = getattr(params, "bracket_distance_min_f", 3.0)
            # Relax bracket distance when ensemble members strongly agree
            if ensemble_std_f is not None and ensemble_std_f < 2.0:
                _bracket_min = max(1.5, _bracket_min * 0.6)  # 2.5 → 1.5°F
            elif ensemble_std_f is not None and ensemble_std_f < 3.0:
                _bracket_min = max(2.0, _bracket_min * 0.8)  # 2.5 → 2.0°F
            if high_f is not None and consensus_f is not None:
                if abs(high_f - consensus_f) < _bracket_min:
                    _rej["bracket_too_close"] = _rej.get("bracket_too_close", 0) + 1
                    continue

            # Determine side
            side = "YES" if fair_value > market_price else "NO"

            # Skip contracts where our side costs too much — poor risk/reward
            if side == "NO" and (1 - market_price) >= _expensive_threshold:
                _rej["our_side_too_expensive"] = _rej.get("our_side_too_expensive", 0) + 1
                continue
            if side == "YES" and market_price >= _expensive_threshold:
                _rej["our_side_too_expensive"] = _rej.get("our_side_too_expensive", 0) + 1
                continue

            if side == "NO":
                # For NO, effective model prob is (1 - fair_value) vs (1 - market_price)
                eff_model_prob = 1.0 - fair_value
                eff_market_price = 1.0 - market_price
            else:
                eff_model_prob = fair_value
                eff_market_price = market_price

            # Skip tail contracts outside price range.
            # Range is controlled by params.eff_price_min / eff_price_max.
            _price_in_range = params.eff_price_min <= eff_market_price <= params.eff_price_max
            if not _price_in_range:
                # Allow extreme-price contracts through ONLY when raw edge is very large.
                # eff_model_prob is already computed above (lines 301-307).
                _quick_edge = abs(eff_model_prob - eff_market_price)
                if _quick_edge < 0.15:
                    _rej["eff_price_out_of_range"] = _rej.get("eff_price_out_of_range", 0) + 1
                    continue
                # Monster edge detected — let it through. The round-trip cost filter,
                # exec_price_min/max filter, edge threshold, and liquidity check below
                # still apply, so bad trades are still rejected.

            raw_edge = eff_model_prob - eff_market_price

            # Executable price — select the correct ask ladder for the trade side.
            # main.py stores: "yes" = YES ask prices, "no" = (1 - YES bid prices) = NO ask prices.
            # To buy YES: use "yes" key directly (YES asks, ascending).
            # To buy NO:  use "no" key directly (NO asks = 1 - YES bids, ascending).
            # No inversion needed — the keys already represent what we pay for each side.
            raw_ob = market.get("orderbook")
            orderbook: Optional[list[OrderbookLevel]] = None
            if raw_ob:
                if isinstance(raw_ob, dict):
                    key = "yes" if side == "YES" else "no"
                    source = raw_ob.get(key, [])
                    orderbook = sorted(
                        [OrderbookLevel(price=lv["price"], size_usd=lv["size_usd"])
                         for lv in source],
                        key=lambda x: x.price,
                    )
                else:
                    # Backward compat: old flat-list format (YES bids only)
                    orderbook = [
                        OrderbookLevel(price=lv["price"], size_usd=lv["size_usd"])
                        for lv in raw_ob
                    ]

            exec_info = get_executable_price(
                ticker=ticker,
                side=side,
                target_size_usd=market.get("target_size_usd", 100.0),
                fallback_price=eff_market_price,
                orderbook=orderbook,
                params=params,
                exchange=market.get("exchange", "polymarket"),
            )

            executable_edge = eff_model_prob - exec_info.executable_price

            # Filter on actual CLOB execution price.
            # Range controlled by params.exec_price_min / exec_price_max.
            if exec_info.executable_price < params.exec_price_min or exec_info.executable_price > params.exec_price_max:
                _rej["exec_price_out_of_range"] = _rej.get("exec_price_out_of_range", 0) + 1
                continue

            # Pyramid guard: re-entry requires substantially more edge than original
            if _is_pyramid and executable_edge < _pyramid_min_edge:
                _rej["pyramid_edge_insufficient"] = _rej.get("pyramid_edge_insufficient", 0) + 1
                continue

            # U-shaped edge threshold: tighter near settlement (efficient) and far out (noisy)
            lead_hours = _hours_to_settlement(target_date, city) or 48.0
            if lead_hours < 6:
                _base_min_edge = params.near_settlement_edge
            elif lead_hours < 12:
                _base_min_edge = params.medium_settlement_edge
            elif lead_hours < 48:
                _base_min_edge = params.min_executable_edge
            elif lead_hours < 72:
                _base_min_edge = params.medium_settlement_edge
            else:
                _base_min_edge = params.near_settlement_edge
            # City-specific penalty based on forecast difficulty (parameterized + scalable)
            _base_min_edge += self._city_mae_penalty(city, params)
            # Cheap-bucket override
            if market_price < params.cheap_bucket_price:
                _base_min_edge = max(_base_min_edge, params.cheap_bucket_edge_min)
            dynamic_min_edge = _base_min_edge
            # Data-driven city min edge from city_performance
            _city_rec = _city_min_edges.get(city)
            if _city_rec is not None:
                dynamic_min_edge = max(dynamic_min_edge, _city_rec)
            if executable_edge < dynamic_min_edge:
                _rej["edge_below_threshold"] = _rej.get("edge_below_threshold", 0) + 1
                continue
            # Filter: edge must cover round-trip costs with safety margin
            from execution.orderbook import compute_round_trip_cost
            rt_cost = compute_round_trip_cost(exec_info.executable_price, side, params, market.get("exchange", "polymarket"))
            if executable_edge < rt_cost * params.round_trip_safety_factor:
                _rej["below_round_trip_cost"] = _rej.get("below_round_trip_cost", 0) + 1
                continue
            if not exec_info.is_liquid:
                _rej["illiquid"] = _rej.get("illiquid", 0) + 1
                continue

            confidence = compute_forecast_confidence(
                consensus_f=consensus_f,
                threshold=high_f,
                std_f=agreement if agreement and agreement > 0 else params.base_std_f,
                n_models=n_models,
                lead_hours=lead_hours,
                city=city,
                ensemble_std_f=ensemble_std_f,
                ensemble_disagree=ensemble_disagree,
            )

            # Calibrate confidence against historical win rates
            if conn is not None:
                try:
                    confidence = apply_confidence_calibration(conn, confidence)
                except Exception:
                    pass  # use raw confidence on failure

            sig = self._make_signal(
                market_id=market.get("id", ticker),
                ticker=ticker,
                source=market.get("exchange", "kalshi"),
                city=city,
                target_date=target_date,
                market_type=market.get("market_type", "above"),
                low_f=low_f,
                high_f=high_f,
                market_price=market_price,
                fair_value=fair_value,
                executable_price=exec_info.executable_price,
                edge=raw_edge,
                executable_edge=executable_edge,
                # Side-aware effective values for correct Kelly sizing
                effective_prob=eff_model_prob,
                effective_price=exec_info.executable_price,
                effective_edge=executable_edge,
                confidence=confidence,
                consensus_f=consensus_f,
                agreement=agreement,
                n_models=n_models,
                ensemble_std_f=ensemble_std_f,
                lead_hours=lead_hours,
                model_temps_f=model_highs,
                side=side,
                execution_depth_usd=exec_info.depth_usd,
                subtitle=f"consensus={consensus_f:.1f}°F, edge={executable_edge:.3f}",
                yes_token_id=market.get("yes_token_id"),
                no_token_id=market.get("no_token_id"),
            )
            signals.append(sig)

        # Sort by executable_edge × confidence descending
        signals.sort(key=lambda s: s.executable_edge * s.confidence, reverse=True)

        self.last_rejection_counts = _rej
        import sys as _sys
        print(
            f"[value_entry] {len(signals)} signals from {len(markets)} markets. "
            f"Rejections: {dict(_rej)}",
            file=_sys.stderr,
        )
        return signals

    def manage_positions(
        self,
        open_positions: list[dict[str, Any]],
        forecasts: list[ModelForecast],
        params: Params = PARAMS,
        conn: Any = None,
    ) -> list[dict[str, Any]]:
        actions: list[dict[str, Any]] = []

        for pos in open_positions:
            action = self._check_exit(pos, forecasts, params, conn=conn)
            actions.append(action)

        return actions

    def _check_exit(
        self,
        pos: dict[str, Any],
        forecasts: list[ModelForecast],
        params: Params,
        conn: Any = None,
    ) -> dict[str, Any]:
        position_id = pos.get("id")
        city = pos.get("city", "")
        target_date = pos.get("target_date", "")
        entry_price = pos.get("entry_price", 0.5)
        current_price = pos.get("current_price", entry_price)
        side = pos.get("side", "YES")
        high_f = pos.get("high_f")
        low_f = pos.get("low_f")
        market_type = pos.get("market_type", "above")

        # Compute fair value using the canonical pipeline (analytic, no MC noise)
        # Pass conn so bias correction uses the same table as the entry model
        fair_value, consensus_f, _, n_models = compute_fair_value(
            forecasts, city, target_date, market_type, high_f, low_f, params,
            conn=conn, use_mc=False,
        )

        # Net liquidation price accounts for slippage + fees (honest exit cost)
        net_exit = get_exit_price(current_price, side, params)

        # --- Rule 1: Forecast reversal ---
        if fair_value is not None and n_models > 0:
            if side == "YES":
                updated_edge = fair_value - net_exit
            else:
                updated_edge = (1 - fair_value) - net_exit
            if updated_edge < -0.05:
                return {"position_id": position_id, "action": "exit", "reason": "forecast_reversal"}

        # --- Rule 2: Convergence (side-aware) ---
        if fair_value is not None:
            if side == "YES":
                convergence_gap = abs(net_exit - fair_value)
            else:
                convergence_gap = abs(net_exit - (1 - fair_value))
            if convergence_gap < 0.03:
                return {"position_id": position_id, "action": "exit", "reason": "convergence"}

        # --- Rule 3: Stale forecast ---
        stale = _is_forecast_stale(forecasts, city, target_date, params.stale_forecast_hours)
        if stale:
            return {"position_id": position_id, "action": "exit", "reason": "stale_forecast"}

        # --- Rule 4: Pre-settlement thin edge ---
        hours_to_settlement = _hours_to_settlement(target_date, city)
        if hours_to_settlement is not None and hours_to_settlement < 4:
            if side == "YES":
                thin_edge = current_price - entry_price
            else:
                thin_edge = entry_price - current_price
            if thin_edge < 0.03:
                return {"position_id": position_id, "action": "exit", "reason": "pre_settlement"}

        return {"position_id": position_id, "action": "hold", "reason": ""}

    def evaluate(self, recent_trades: list[dict[str, Any]]) -> dict[str, Any]:
        if not recent_trades:
            return {"sharpe": 0.0, "brier": 0.5, "win_rate": 0.0, "trade_count": 0}

        pnls = [t.get("realized_pnl", 0.0) for t in recent_trades]
        wins = sum(1 for p in pnls if p > 0)
        win_rate = wins / len(pnls)

        mean_pnl = statistics.mean(pnls)
        std_pnl = statistics.stdev(pnls) if len(pnls) > 1 else 1e-9
        sharpe = mean_pnl / std_pnl if std_pnl > 0 else 0.0

        brier_scores = [t.get("brier_score") for t in recent_trades if t.get("brier_score") is not None]
        avg_brier = statistics.mean(brier_scores) if brier_scores else 0.25

        return {
            "sharpe": sharpe,
            "brier": avg_brier,
            "win_rate": win_rate,
            "trade_count": len(recent_trades),
        }


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _is_forecast_stale(
    forecasts: list[ModelForecast],
    city: str,
    target_date: str,
    max_hours: float,
) -> bool:
    """Delegate to canonical implementation in risk.guards."""
    return _is_forecast_stale_canonical(forecasts, city, target_date, max_hours)


def _hours_to_settlement(target_date: str, city: str = "") -> Optional[float]:
    """Delegate to canonical DST-aware implementation in risk.guards."""
    return _hours_to_settlement_canonical(target_date, city)
