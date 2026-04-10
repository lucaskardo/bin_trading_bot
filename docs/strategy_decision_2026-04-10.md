# Strategy Decision Document — 2026-04-10
*Grounded in direct code reading. All claims cite file and line number.*

---

## Section 1: Actual Code Control Flow

### Entry point
`main.py:autoloop()` (line ~1658) — `while True`, calls `run_once()` per `POLL_INTERVAL_S`.

### Per-cycle orchestrator: `main.py:run_once()` (line 1105)
1. Copies `PARAMS` via `dataclasses.replace()` → `_cycle_params` (singleton never mutated)
2. Applies `PAPER_PARAMS_OVERRIDES` if paper mode
3. `_fetch_markets()`, `_fetch_forecasts()`
4. `_settle_expired_positions(conn, open_positions)` → `(settlement_results, force_close_positions)` **[runs before brain]**
5. `brain.run_cycle(markets, forecasts, open_positions, settlement_results, ...)`

### Core cycle: `Brain.run_cycle()` (brain.py:212) — 8 steps
- **Step 0 pre**: regime detection, drift circuit breaker (CUSUM), immune memory, observational mode
- **Step 0d**: forecast freshness gate — skips signal generation if ALL stamped forecasts stale (prevents mass stale-exit cascade without touching positions)
- **Step 1**: signal generation — `ValueEntryStrategy.generate_signals()` + 8 other strategy objects
- **Step 2**: lifecycle — `run_lifecycle_cycle(positions, forecasts, settlement_results, params)` — manages exits and state transitions
- **Steps 3–5**: score strategies, allocate capital, select/size signals (Kelly with Beta-posterior)
- **Step 6**: execute orders (with re-entry cooldown per ticker)
- **Step 7**: post-cycle reconciliation
- **Step 8**: learning loops (accuracy, residuals, contextual weights, drift, calibration, city performance, edge decay, param evolution, strategy promotion)

### Signal filter chain: `strategies/value_entry.py:generate_signals()` (line 126)
Each market goes through: `no_forecast` → `stale_forecast` → `excluded_city` → `same_day_skip` → `no_orderbook` → `exec_price_out_of_range` → `spread_too_wide` → `side_too_expensive` → `edge_below_threshold` (U-shaped by lead time, cheap_bucket floor, city MAE penalty). Any rejection increments a counter and continues — no exception paths.

### Signal selection: `strategy_router/selector.py:select_signals()`
- Gate: `city_counts.get(sig.city, 0) >= params.max_positions_per_city` → `city_limit` (line 143)
- Basket gate: `max_signals_per_basket` per (city, target_date, market_type, side)
- Kelly sizing: `Kelly(p, odds) × confidence × bankroll_pct × position_cap × budget`

### Lifecycle check order: `execution/lifecycle.py:process_position()`
1. Terminal guard (no-op if already terminal)
2. **Settlement check** (priority — WON/LOST if settlement_result provided)
3. No current price gate → `no_current_price` hold
4. OPENED → HOLDING transition
5. Stale/missing forecast → `no_coverage_hold` or `stale_forecast` exit
6. Forecast reversal (lead-time-aware thresholds) → `forecast_reversal`
7. EV exit → `exit_ev_negative`
8. Pre-settlement exit (disabled in paper mode) → `EXITED_PRE_SETTLEMENT`
9. Max hold time → `EXITED_STOP`
10. Default: HOLDING

---

## Section 2: Structural Bypass Claims — Verdict

### Claim 1: `exec_price_min=0.30` bypassed; positions entered at 0.130–0.220

**Finding: INCORRECT.**

Relevant code (`strategies/value_entry.py:374-378`):
```python
if exec_info.executable_price < params.exec_price_min or exec_info.executable_price > params.exec_price_max:
    _rej["exec_price_out_of_range"] += 1
    continue
```

Paper mode overrides (`main.py:55`):
```python
"exec_price_min": 0.12,
```

In paper mode `exec_price_min = 0.12`, not 0.30. Entry prices 0.130, 0.152, 0.197, 0.220 are all above 0.12 and pass legitimately. The cheap_bucket mechanism (`value_entry.py:399-400`) only raises the minimum required edge when `market_price < cheap_bucket_price` — it does NOT bypass the price filter. The audit compared positions against the live default (0.30) rather than the paper override (0.12).

**Verdict: Not a bug. Documented intentional paper-mode override.**

---

### Claim 2: `max_positions_per_city=3` bypassed; dashboard shows cities at 5

**Finding: INCORRECT.**

Relevant code (`strategy_router/selector.py:142-147`):
```python
# --- Gate 2: Per-city limit ---
if city_counts.get(sig.city, 0) >= params.max_positions_per_city:
    order["size_usd"] = 0.0
    order["reason_skipped"] = "city_limit"
    orders.append(order)
    continue
```

Paper mode override (`main.py:67`):
```python
"max_positions_per_city": 5,
```

In paper mode the limit is 5. Dashboard showing ATL=5, MIA=5, SF=5 means the bot hit exactly the paper limit — the gate is working. The audit compared against the live default (3) rather than the paper override (5). The limit is per-city total count (no per-side or per-target-date distinction), which is by design.

**Verdict: Not a bug. Documented intentional paper-mode override.**

---

## Section 3: Settlement Diagnosis and Fix

### Why 30 positions closed as EXITED_STOP, 0 as WON/LOST

**Two-sided date off-by-one error.** Both halves of the settlement path use a date comparison, but with opposite semantics — and they cancelled each other out.

#### Half 1: `main.py:_settle_expired_positions()` (line 688)
```python
if date.fromisoformat(td) >= today:
    continue  # not yet settled
```
Positions with `target_date == today` are **skipped**. Settlement data fetch only runs for strictly past dates.

#### Half 2: `execution/lifecycle.py:process_position()` (line 202, pre-fix)
```python
_td_past = _date.fromisoformat(target_date) <= _date.today()
```
When `_td_past = True` (which is true for `target_date == today`), the `no_coverage_hold` branch is bypassed and execution falls through to the `stale_forecast` exit.

#### What happened to April 10 positions (target_date=2026-04-10, cycle run on 2026-04-10):
1. `_settle_expired_positions`: `2026-04-10 >= 2026-04-10` → True → **skip**, no settlement_result
2. lifecycle receives `settlement_result = None` → skips WON/LOST path
3. `_is_forecast_stale()` returns True (Open-Meteo rejects past/same-day date requests, so no fresh forecast exists)
4. `_forecast_coverage_status()` returns `"missing"`
5. Pre-fix: `2026-04-10 <= 2026-04-10` → True → fall through to **stale_forecast exit**

Result: all April 10 positions closed at 08:34:20 with `EXITED_STOP / stale_forecast`.

#### Why the NOAA data wasn't available on April 10:
NOAA CDO daily temperature observations are typically reported on the following day. On April 10, the actual high for April 10 does not yet exist in the CDO API. This is expected behavior — settlement was designed to run the day AFTER target_date. The bug is that lifecycle didn't respect this and force-exited on settlement day itself.

#### Fix applied: `execution/lifecycle.py:202`
```python
# BEFORE (bug): target_date == today treated as "past" → stale exit fires
_td_past = _date.fromisoformat(target_date) <= _date.today()

# AFTER (fix): target_date == today is "current" → no_coverage_hold fires
_td_past = _date.fromisoformat(target_date) < _date.today()
```

#### Correct post-fix behavior:
- **Settlement day (target_date == today)**: lifecycle returns `no_coverage_hold` → position held
- **Day after (target_date < today)**: `_settle_expired_positions` picks it up, fetches NOAA data (now available), generates `settlement_result` → lifecycle transitions to WON/LOST

#### Regression test added: `tests/test_lifecycle_fix.py:TestSettlementDayHolding`
- `test_settlement_day_produces_no_coverage_hold` — verifies `target_date == today` → `no_coverage_hold`
- `test_yesterday_with_missing_forecasts_still_exits` — verifies `target_date < today` still → `stale_forecast`
- All 14 lifecycle fix tests pass. Full suite: 7 known pre-existing failures, no new failures.

#### Is this the only settlement gap?
Yes. `risk/reconciliation.py` has a fallback path that can set WON/LOST from exchange data (`auto_correct=True`), but it requires a live exchange reporting a resolved status — not applicable in paper mode. The Polymarket client (`clients/polymarket_client.py`) has no resolution-checking methods; it is a market-data fetcher only. The entire WON/LOST path in paper mode flows through `_settle_expired_positions` → `settlement_result` → `lifecycle.process_position()`. The fix above closes the only gap.

---

## Section 4: Rebuild vs Patch — Recommendation

### Is the architecture coherent?

**Yes.** The control flow is: fetch data → settle expired positions → generate signals (fair-value edge relative to market price) → lifecycle exits → select/size (Kelly) → execute → learn. Each stage is correctly isolated (bulkhead pattern), failures degrade gracefully. The canonical `compute_fair_value()` function is used consistently. The paper/live param split is implemented correctly via `dataclasses.replace()`.

The architecture is a **distribution-based pricing strategy**, not a naive directional bet. `ValueEntryStrategy` calls `compute_fair_value()` which uses ensemble forecasts to build a temperature distribution, then computes edge as `fair_value - net_execution_cost`. Entry only fires when edge exceeds a lead-time-adjusted minimum. This is the correct structure for weather-derivative markets.

### What the data says

- Walk-forward (94 days): 94.9% win rate, Sharpe 16.96, Brier 0.078
- ECMWF MAE 1.41°F (best model); GFS 2.05°F, ICON 2.01°F
- Rejection funnel: 51.4% "our_side_too_expensive" — the bot is correctly identifying already-priced markets and not entering
- Exclusions (SEO 6.45°F, LA ECMWF 7.31°F MAE) are working
- Feature flags (conformal, contextual weights) deliberately off pending residual coverage

### What was wrong

Exactly one bug: the date comparison on settlement day prevented any paper position from ever reaching WON/LOST. This is a data-collection failure, not a strategy failure. The bot has been running valid strategy logic for weeks — it just couldn't close the accounting loop.

### Two disputed bypass claims: both false

The external audit's "bypass" findings were based on comparing paper-mode behavior against live-mode defaults. The overrides are explicit, documented in `PAPER_PARAMS_OVERRIDES`, and correct. No strategy logic was bypassed.

### Minimum prerequisite for calibration

1. ✅ **Settlement fix** (this session) — positions will now reach WON/LOST
2. 🔲 **1–2 weeks of paper cycles post-fix** — accumulate 50+ settlements for accurate calibration data
3. 🔲 **Enable conformal overlay** — once short/medium lead buckets have 20+ residuals each (currently 591/623 are in the "long" bucket)

### Recommendation: PATCH

Do not rebuild. The architecture is sound, the strategy logic is correct, and the only production bug was a single off-by-one date comparison. The rebuild case would require evidence that the strategy logic is fundamentally wrong — the walk-forward data shows the opposite.

**Next session priorities (in order):**
1. Restart the paper bot. Verify the first cycle after April 10 produces WON/LOST for the April 10 positions (NOAA data for April 10 should be available by April 11).
2. After 50+ settlements: re-enable learning loops and check calibration.
3. After short/medium residual buckets reach 20+: enable conformal overlay (`use_conformal_overlay=True`).
4. Revisit live promotion decision after 100+ clean settlements with accurate edge estimates.
