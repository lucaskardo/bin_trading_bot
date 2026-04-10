# Strategy Control Flow — 2026-04-10
*Derived from direct code reading. No inference or speculation.*

---

## Top-Level Entry Point

**`main.py:autoloop()`** (line ~1658) — `while True` loop.
- Calls `run_once(paper=True, cycle_number=n, conn=_loop_conn)` each iteration.
- Error handling: circuit breaker at 5 consecutive failures, DB-lock retry, timeout skip.

---

## Per-Cycle Orchestrator

**`main.py:run_once()`** (line 1105)

Params read: `PAPER_PARAMS_OVERRIDES` (applied via `dataclasses.replace()` to a fresh `_cycle_params` copy — PARAMS singleton never mutated).

Key actions in order:
1. `startup_checks()` — pre-trade assertions
2. `rotate_backup()` — non-critical
3. Kill-switch check — writes audit row, loads promoted params if `AUTO_PROMOTION_ENABLED=true`
4. Apply `PAPER_PARAMS_OVERRIDES` if paper mode
5. Instantiate `PaperExecutor` or `PolymarketExecutor`
6. Instantiate `Brain(conn, _cycle_params, dry_run=False, executor, paper_mode)`
7. `_fetch_markets()`, `_fetch_forecasts()`
8. `_load_open_positions(conn)` — first load
9. **`_settle_expired_positions(conn, open_positions)`** → `(settlement_results, force_close_positions)`
10. `_load_open_positions(conn)` — second load (post-settlement)
11. `brain.run_cycle(markets, forecasts, open_positions, settlement_results, force_close_positions)`
12. `_resolve_outstanding()` — calibrator
13. `_maybe_run_autoresearch()` — if kill-switch enabled
14. `_write_cycle_metrics()`

Calls next: `Brain.run_cycle()`

---

## Core Cycle Engine

**`strategy_router/brain.py:Brain.run_cycle()`** (line 212)

### Step 0 (pre): Regime Detection
- `detect_regime(conn)` → `_regime, _regime_overrides`
- Applies overrides via `dataclasses.replace()` (never mutates `self.params`)

### Step 0b: Drift Circuit Breaker
- `detect_drift_v2(conn)` (CUSUM) with `detect_drift()` fallback
- On alert: halves `max_kelly_fraction`, doubles `min_executable_edge`
- `_freeze_entries = True` if `freeze_entries` in alert

### Step 0c: Component Health + Immune Memory
- `load_component_health()`, `apply_immune_memory()`
- `check_observational_mode_triggers()` — loss streak/drawdown → freeze entries

### Step 0d: Pre-Cycle Forecast Freshness Gate
- If all stamped forecasts are stale (`_forecast_coverage_status == "fresh"` for none): sets `_skip_signals_stale = True`
- Suppresses signal generation without touching positions (prevents mass stale-forecast exits from cascade)

### Step 1: Signal Generation
- Iterates `self.strategies` — each strategy's `generate_signals()` called independently (bulkhead)
- Primary strategy: `ValueEntryStrategy` in `strategies/value_entry.py`
- Rejection reasons emitted here: `exec_price_out_of_range`, `edge_below_threshold`, `city_limit` (in selector), `pyramid_edge_insufficient`, `basket_limit`, `cooldown_blocked`

### Step 2: Lifecycle Management
```python
lifecycle_actions = run_lifecycle_cycle(
    positions, forecasts, settlement_results, params, conn, skip_stale_exit
)
```
- `skip_stale_exit=True` when 0 forecasts or fewer than 30% of positions have forecasts
- Calls `process_position()` per position — see lifecycle section below

### Step 3: Score Strategies
- `score_all_strategies(strategy_names, conn, params, lookback_days=30)`

### Step 4: Allocate Capital
- `allocate(eligible_scores, bankroll, params)` — paper mode: all strategies eligible

### Step 5: Select and Size Signals
- `select_signals(all_signals, allocations, positions, bankroll, params, ...)`
- Kelly sizing with Beta-posterior uncertainty, per-city gate, per-basket gate

### Step 5.5: Opportunity Sidecars
- Shadow league, experiment workers — all bulkheaded

### Step 6: Execute Orders
- Re-entry cooldown check per ticker (stale_forecast: 60 min, no_coverage_hold: 360 min)
- `executor.execute_order()` — PaperExecutor in paper mode

### Step 7: Post-Cycle Reconciliation
- `_post_cycle_reconciliation(conn)`

### Step 8: Learning Loops
- `compute_accuracy_stats`, `collect_forecast_residuals`, `compute_contextual_weights`, `update_knowledge`, `detect_drift_v2`, loss_autopsy, calibration, conformal, city performance, edge decay, param evolution, strategy promotion, sidecar promotion

---

## Signal Generation Filter Chain

**`strategies/value_entry.py:ValueEntryStrategy.generate_signals()`** (line 126)

Rejection reasons (in order):
1. `no_forecast` — no ModelForecast for (city, target_date)
2. `stale_forecast` — forecast too old per `stale_forecast_hours`
3. `excluded_city` — city in `underperforming_cities_exclude`
4. `same_day_skip` — market settles today and `skip_same_day_markets=True`
5. `no_orderbook` — orderbook fetch failed
6. `exec_price_out_of_range` — executable price outside `[exec_price_min, exec_price_max]`
7. `spread_too_wide` — spread > `max_spread`
8. `side_too_expensive` — our side costs >= `max_side_cost`
9. `our_side_too_expensive` — combined buy cost
10. `edge_below_threshold` — executable_edge < dynamic_min_edge (U-shaped: near_settlement → medium → min → medium → near_settlement by lead hours; cheap_bucket raises floor; city MAE penalty added)

Params read: `exec_price_min`, `exec_price_max`, `max_spread`, `max_side_cost`, `cheap_bucket_price`, `cheap_bucket_edge_min`, `near_settlement_edge`, `medium_settlement_edge`, `min_executable_edge`, `city_mae_penalty_scale`, `stale_forecast_hours`, `skip_same_day_markets`, `underperforming_cities_exclude`

Calls next: signals returned to `run_cycle()` Step 1

---

## Signal Selection and Sizing

**`strategy_router/selector.py:select_signals()`**

Per-signal gates:
- Gate 1: `size_usd == 0` (zero allocation) → skip
- Gate 2: `city_counts.get(sig.city, 0) >= params.max_positions_per_city` → `city_limit` rejection
- Gate 3: basket limit `max_signals_per_basket` per (city, target_date, market_type, side)

Kelly sizing:
```
size = Kelly(p, odds) * confidence * bankroll_pct_cap * max_position_usd_cap * budget_cap
```
- Kelly uses Beta-posterior `ppf(0.10)` when city win/loss history available
- Paper mode: `bankroll_pct = 0.03`, `max_pos = min(max_position_usd, 300)`

---

## Lifecycle Check Order

**`execution/lifecycle.py:process_position()`**

For each open position (per cycle):
1. **Terminal guard** (line ~122) — if already terminal, no-op
2. **Settlement check** (line 134, PRIORITY) — if `settlement_result is not None`: return WON/LOST
3. **No current price gate** — if `current_price is None`: hold (`no_current_price`)
4. **OPENED → HOLDING transition** (line ~169) — first cycle after entry
5. **Forecast staleness** (line 194):
   - `_is_forecast_stale()` outer gate
   - `_forecast_coverage_status()` inner discriminator:
     - `"missing"` + `target_date > today`: `no_coverage_hold`
     - `"missing"` + `target_date <= today`: fall through to `stale_forecast` exit ← **BUG: see decision doc**
     - `"stale"`: `stale_forecast` exit
6. **Exit Rule 2: Forecast reversal** (line ~238) — fair_value dropped below threshold (lead-time-aware: ≤48h→-0.05, ≤72h→-0.08, >72h→-0.10)
7. **Exit Rule 3: EV exit** (line ~265) — hold vs exit EV comparison
8. **Exit Rule 4: Pre-settlement exit** (line ~284) — `pre_settlement_exit_enabled` gate; <4h to settlement with thin edge → `EXITED_PRE_SETTLEMENT` *(disabled in paper mode via PAPER_PARAMS_OVERRIDES)*
9. **Exit Rule 5: Max hold time** (line ~303) — `max_hold_hours` exceeded → `EXITED_STOP`
10. **Default** — HOLDING

---

## Settlement Data Path

**`main.py:_settle_expired_positions()`** (line ~657)

Filter: `if date.fromisoformat(td) >= today: continue` — only processes strictly past dates.

For each expired position:
- Batches by (city, target_date) — one NOAA fetch per unique pair (with 3× retry)
- `fetch_settlement(city, date)` → `{"actual_high_f": float, "station": str, "source": str}`
- If `actual_high is None`: position added to `force_close_positions` if >3 days old
- Otherwise: evaluates outcome (above/below/band) → `results[pos_id] = {"won": bool, "actual_high_f": float}`

Settlement check in lifecycle fires ONLY when `results[pos_id]` exists. For `target_date == today`, it never exists.

---

## Key Paper Mode Overrides (PAPER_PARAMS_OVERRIDES)

| Param | Default | Paper |
|---|---|---|
| `exec_price_min` | 0.30 | 0.12 |
| `exec_price_max` | 0.75 | 0.88 |
| `cheap_bucket_price` | 0.15 | 0.05 |
| `max_positions_per_city` | 3 | 5 |
| `stale_forecast_hours` | 6 | 48 |
| `max_hold_hours` | 48 | 120 |
| `pre_settlement_exit_enabled` | True | False |
| `max_kelly_fraction` | 0.15 | 0.25 |
