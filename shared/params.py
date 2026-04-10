"""
Central parameter store for the weather trading bot.

All tuneable constants live here. The calibrator may update numeric fields
at runtime; do not import individual values at module level — always read
through the Params instance so updates are reflected.
"""

from dataclasses import dataclass, field


@dataclass
class Params:
    # ------------------------------------------------------------------ #
    # Router weights (must sum to 1.0)
    # ------------------------------------------------------------------ #
    router_w_sharpe: float = 0.35
    router_w_calibration: float = 0.30
    router_w_exec: float = 0.20
    router_w_dd: float = 0.10
    router_w_instability: float = 0.05
    router_temperature: float = 10.0  # softmax temperature

    # ------------------------------------------------------------------ #
    # Execution
    # ------------------------------------------------------------------ #
    taker_fee_pct: float = 0.01          # 1% Kalshi taker fee
    slippage_buffer_cents: float = 1.0   # additional 1¢ slippage buffer
    min_depth_usd: float = 50.0          # minimum orderbook depth to trade
    min_open_interest: int = 20          # minimum open interest (contracts)

    # ------------------------------------------------------------------ #
    # Risk
    # ------------------------------------------------------------------ #
    max_cluster_exposure_pct: float = 0.15   # max 15% bankroll in one cluster
    max_city_exposure_pct: float = 0.15      # max 15% bankroll of gross notional in one city
    max_portfolio_var95_pct: float = 0.10    # halt/reject if proxy daily VaR95 exceeds 10% bankroll
    same_city_corr: float = 0.85
    same_cluster_corr: float = 0.50
    cross_cluster_corr: float = 0.20
    max_positions_per_city: int = 3
    max_signals_per_basket: int = 1         # max signals per (city, target_date, market_type, side) ladder basket
    stale_forecast_hours: float = 25.0       # halt if forecast older than this (ECMWF publishes every 12h; 25h = 2× buffer)
    max_hold_hours: float = 48.0             # max hours before force-closing a position (only fires post-settlement)
    max_round_trips_per_day: int = 3
    max_position_usd: float = 600.0          # hard ceiling per position regardless of bankroll
    min_position_size_usd: float = 15.0      # skip orders below this size (not a PRE-TRADE FAIL, just too small)

    # ------------------------------------------------------------------ #
    # Forecasting / calibration
    # ------------------------------------------------------------------ #
    base_std_f: float = 4.0              # baseline forecast uncertainty (°F)
    temp_scaling_T: float = 1.5          # Platt scaling temperature (1 = no change)
    use_differential_evolution: bool = True
    walk_forward_windows: int = 5
    temp_scaling_range: tuple[float, float] = (0.7, 1.8)

    # ------------------------------------------------------------------ #
    # Signal filters
    # ------------------------------------------------------------------ #
    min_executable_edge: float = 0.05    # minimum edge after fees/slippage (validated: 0.05 > 0.10)

    # Price range filters (were hardcoded in value_entry.py)
    eff_price_min: float = 0.30           # min effective market price accepted
    eff_price_max: float = 0.70           # max effective market price accepted
    exec_price_min: float = 0.30          # min CLOB executable price accepted
    exec_price_max: float = 0.75          # max CLOB executable price accepted
    max_spread: float = 0.15              # max bid/ask spread accepted
    max_side_cost: float = 0.85           # reject if our side costs >= this
    cheap_bucket_price: float = 0.15      # price threshold for cheap-bucket override
    cheap_bucket_edge_min: float = 0.12   # min edge when market_price < cheap_bucket_price
    near_settlement_edge: float = 0.08    # min edge for lead < 6h or lead >= 72h
    medium_settlement_edge: float = 0.06  # min edge for 6h <= lead < 12h or 48h <= lead < 72h

    # Execution quality
    round_trip_safety_factor: float = 1.5  # edge must exceed rt_cost * this (was hardcoded in selector.py)
    min_confidence: float = 0.0          # minimum model confidence to signal
    min_kelly_fraction: float = 0.01     # skip bets below 1% Kelly
    max_kelly_fraction: float = 0.15     # cap at 15% Kelly (validated: 0.15 > 0.10 on train+test)
    use_monte_carlo: bool = True          # use MC probability engine vs Gaussian CDF
    use_empirical_ensemble: bool = True  # use true ensemble members when available
    use_conformal_overlay: bool = False
    use_contextual_weights: bool = False
    monte_carlo_samples: int = 500       # MC samples per probability estimate
    # Time-decaying edge threshold: min_edge = base_edge + alpha * exp(beta * hours_to_settlement)
    # At 48h: base_edge + alpha * exp(48 * beta); at 2h: base_edge + alpha * exp(2 * beta)
    edge_decay_alpha: float = 0.002      # additional edge required at max lead (72h+)
    edge_decay_beta: float = 0.05        # decay exponent (controls shape of falloff)

    # Bracket distance guard: skip brackets too close to model consensus.
    # Validated: 2.0 outperforms 6.0 by 5-10x PnL on 90d, 7-city walk-forward test.
    # Near-consensus markets DO have edge when model diverges from market price.
    bracket_distance_min_f: float = 2.0  # skip if |threshold - consensus| < this (was 6.0)
    skip_same_day_markets: bool = False   # allow same-day markets (validated: +$125 PnL)

    anomaly_z_threshold: float = 2.0       # flag forecast as outlier if > N std from climate mean
    anomaly_dampen_factor: float = 0.10    # dampen fair_value toward 0.5 by this fraction for outliers

    # City MAE penalty: added to min_edge threshold to account for forecast accuracy by city.
    # city_mae_penalty_scale=0.0 disables all penalties (useful in paper mode).
    city_mae_penalty_default: float = 0.02  # penalty for cities not in _CITY_MAE_PENALTY
    city_mae_penalty_scale: float = 1.0     # multiplier on all MAE penalties (0=disabled)

    # Forecast horizon: maximum days ahead to fetch forecasts for.
    # Open-Meteo forecast API supports ~16 days; beyond this no data exists.
    max_forecast_horizon_days: int = 16

    # Re-entry cooldowns: prevent churn after stale or no-coverage exits.
    stale_reentry_cooldown_minutes: float = 60.0
    no_coverage_reentry_cooldown_minutes: float = 360.0

    # Bankroll floor — order is rejected if post-trade bankroll would drop below this
    min_bankroll_floor: float = 100.0

    # Pre-settlement exit: disable in paper mode so positions reach WON/LOST instead of EXITED_PRE_SETTLEMENT
    pre_settlement_exit_enabled: bool = True

    # ------------------------------------------------------------------ #
    # Cluster definitions
    # ------------------------------------------------------------------ #
    clusters: dict[str, list[str]] = field(default_factory=lambda: {
        "northeast":     ["NYC", "BOS", "DC", "PHI", "TOR"],
        "southeast":     ["MIA", "ATL"],
        "central_us":    ["CHI", "DAL", "HOU", "AUS", "DEN"],
        "west_us":       ["LA", "SF", "SEA", "PHX"],
        "europe":        ["LON", "PAR", "MUN"],
        "east_asia":     ["SEO", "TYO", "HKG", "SHA", "TPE", "BEJ", "CQG", "SZX", "WUH"],
        "oceania":       ["AKL", "WEL"],
        "south_america": ["BUE", "SAO"],
    })

    underperforming_cities_exclude: set = field(default_factory=set)
    data_driven_model_exclusions: dict = field(default_factory=dict)
    # Format: {city: set_of_model_names}. Computed from KnowledgeStore per cycle.
    # Falls back to hardcoded exclusions in compute_fair_value when empty.

    def __post_init__(self) -> None:
        if not (0 < self.eff_price_min < self.eff_price_max < 1):
            raise ValueError(
                f"eff_price range invalid: [{self.eff_price_min}, {self.eff_price_max}]"
            )
        if not (0 < self.exec_price_min < self.exec_price_max < 1):
            raise ValueError(
                f"exec_price range invalid: [{self.exec_price_min}, {self.exec_price_max}]"
            )
        if self.round_trip_safety_factor < 0.5:
            raise ValueError(
                f"round_trip_safety_factor too low: {self.round_trip_safety_factor}"
            )


# Module-level singleton — import this everywhere
PARAMS = Params()


def get_cluster(city: str, params: Params | None = None) -> str | None:
    """Return the cluster name for *city*, or None if not in any cluster."""
    p = params or PARAMS
    for cluster_name, cities in p.clusters.items():
        if city in cities:
            return cluster_name
    return None
