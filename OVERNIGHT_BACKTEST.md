# Overnight Task 2: Walk-Forward Backtest + Parameter Sweep

You have all night. The paper trading loop is running separately — DO NOT
touch it or data/bot.db.

Use a SEPARATE database for all backtest work: data/backtest.db

## Rules
- Follow CLAUDE.md mandatory verification after every file change
- All backtest data goes in data/backtest.db (NOT data/bot.db)
- Do NOT stop or interfere with the running paper loop
- Commit after each major milestone
- Push to origin/main after each commit
- If network calls fail, retry with backoff. Open-Meteo is free but rate-limited.

---

## Phase 1: Data Backfill (Historical Forecasts + Actuals)

### 1a. Check existing backfill infrastructure
```bash
ls -la scripts/backfill.py research/calibrator.py research/walk_forward.py research/optimizer.py 2>/dev/null
head -80 scripts/backfill.py 2>/dev/null
head -80 research/walk_forward.py 2>/dev/null
```

### 1b. Backfill historical forecast data
Use Open-Meteo's Historical Forecast API to download what GFS/ECMWF/ICON
predicted for each of our 34 cities over the last 90 days.

API: `https://historical-forecast-api.open-meteo.com/v1/forecast`
Params: latitude, longitude, start_date, end_date, hourly=temperature_2m,
        models=gfs_seamless,ecmwf_ifs04,icon_seamless

Store in data/backtest.db using same schema as the production forecasts table.

### 1c. Backfill actual temperatures (settlement truth)
Use Open-Meteo's Historical Weather API for actual observed temperatures:
API: `https://archive-api.open-meteo.com/v1/archive`
Params: latitude, longitude, start_date, end_date, daily=temperature_2m_max

Use AIRPORT coordinates from CITY_COORDS (not city centers).
Store in data/backtest.db settlement_cache table.

### 1d. Verify data quality
```sql
-- In data/backtest.db:
SELECT COUNT(*) as forecast_rows FROM forecasts;
SELECT COUNT(DISTINCT city) as cities FROM forecasts;
SELECT MIN(target_date), MAX(target_date) FROM forecasts;
SELECT COUNT(*) as settlement_rows FROM settlement_cache;
-- Should have: 34 cities × ~90 days × 3 models = ~9,000+ forecast rows
-- Should have: 34 cities × ~90 days = ~3,000+ settlement rows
```

---

## Phase 2: Walk-Forward Backtest

### 2a. Build or update the backtest script
Create/update `scripts/walk_forward_backtest.py` that:

1. Reads historical forecasts and actuals from data/backtest.db
2. For each historical date (chronologically):
   a. Simulate market creation: for actual_high_f, create synthetic markets
      at thresholds: actual ± [-8, -4, -2, 0, +2, +4, +8]°F
      (above/below markets at each threshold)
   b. Simulate market prices: compute "true" probability from outcome,
      add noise (±5-10%) to simulate market inefficiency
   c. Run compute_fair_value() using only forecasts available BEFORE
      that date (walk-forward — no lookahead)
   d. Run the full signal pipeline: entry signals, filters, Kelly sizing
   e. Settle: compare forecast vs actual, compute PnL
3. Track everything: trades taken, win rate, PnL, Brier score, per-city stats

### 2b. Run baseline backtest with current parameters
```bash
python3 scripts/walk_forward_backtest.py \
  --db data/backtest.db \
  --start 2026-01-15 \
  --end 2026-03-28 \
  --output data/backtest_baseline.json
```

Print detailed results:
- Total trades, win rate, total PnL, avg PnL per trade
- Sharpe ratio (if enough trades)
- Brier score (probability calibration)
- Per-city breakdown
- Per-month breakdown
- Distribution of edge sizes at entry

### 2c. Verify walk-forward integrity
Confirm no lookahead bias:
- Forecasts used for each day must have fetched_at < that day
- Bias corrections must only use settlements before that day
- No future data leaks anywhere

---

## Phase 3: Parameter Sweep

### 3a. Single-variable sweeps
Test each parameter independently while holding others at defaults.
Run the backtest for each value:

```python
SWEEP_PARAMS = {
    'base_std_f':           [3.0, 3.5, 4.0, 4.5, 5.0, 5.5, 6.0, 7.0, 8.0],
    'temp_scaling_T':       [0.5, 0.75, 1.0, 1.25, 1.5, 2.0],
    'min_executable_edge':  [0.04, 0.06, 0.08, 0.10, 0.12, 0.15],
    'bracket_distance_min_f': [2.0, 3.0, 4.0, 5.0, 6.0, 8.0],
    'max_kelly_fraction':   [0.02, 0.03, 0.05, 0.08, 0.10],
    'convergence_exit_threshold': [0.02, 0.03, 0.04, 0.05],
    'reversal_exit_threshold':    [0.08, 0.10, 0.12, 0.15],
}
```

### 3b. Output sweep results
For each parameter, print a table:

```
=== base_std_f SWEEP ===
Value  | Trades | Win%  | PnL     | Brier | Sharpe
-------|--------|-------|---------|-------|-------
3.0    | 420    | 72.1% | +$180   | 0.178 | 1.42
3.5    | 408    | 71.3% | +$168   | 0.181 | 1.38
4.0    | 395    | 70.0% | +$155   | 0.183 | 1.31
5.0*   | 380    | 68.4% | +$142   | 0.189 | 1.24  ← current
6.0    | 350    | 66.2% | +$95    | 0.195 | 1.08
7.0    | 310    | 64.0% | +$40    | 0.202 | 0.82
(*) = current setting
```

### 3c. Variable importance ranking
After all sweeps, rank parameters by PnL range (max - min across sweep):

```
=== VARIABLE IMPORTANCE ===
#1  base_std_f            PnL range: $140  → MOST IMPACTFUL
#2  min_executable_edge   PnL range: $98
#3  bracket_distance_min_f PnL range: $72
#4  temp_scaling_T        PnL range: $55
#5  max_kelly_fraction    PnL range: $42
#6  convergence_exit      PnL range: $18
#7  reversal_exit         PnL range: $12
```

### 3d. Save results
Save all sweep results to `data/sweep_results.json` with full details.

---

## Phase 4: Multi-Variable Optimization (if time permits)

### 4a. Optimize top 3 most impactful variables together
Use scipy.optimize.differential_evolution or a grid search over the
top 3 parameters from the importance ranking.

Use walk-forward cross-validation:
- Train on first 60% of dates
- Validate on next 20%
- Test on final 20%
- Only promote params that improve on BOTH validation AND test

### 4b. Recommended parameter changes
```
=== OPTIMIZATION RESULT ===
                    Current  → Optimized  | Improvement
base_std_f:         5.0      → 4.2        | +$38 PnL
min_edge:           0.10     → 0.08       | +$22 PnL
bracket_dist:       6.0      → 4.5        | +$18 PnL

Combined improvement: +$78 PnL (estimated)
Walk-forward validated: YES (test set confirms)
Overfitting risk: LOW (improvement holds out-of-sample)
```

### 4c. Save optimized params
Write recommended params to `data/optimized_params.json`.
Do NOT auto-apply them — just recommend. I'll review and decide.

---

## Phase 5: Calibration Analysis

### 5a. Probability calibration (Brier decomposition)
For the baseline run, compute:
- Reliability: do events predicted at 70% happen ~70% of the time?
- Resolution: are predictions spread out (good) or clustered around 50% (bad)?
- Plot data: for each probability bucket (0-10%, 10-20%, ..., 90-100%),
  what was the actual frequency?

### 5b. Per-city calibration
Which cities are well-calibrated vs poorly-calibrated?
```
=== CITY CALIBRATION ===
City  | Trades | Win%  | Brier  | Bias    | Status
------|--------|-------|--------|---------|--------
NYC   | 52     | 71%   | 0.165  | -0.02   | GOOD
CHI   | 48     | 65%   | 0.198  | +0.04   | OK
SEO   | 35     | 58%   | 0.245  | +0.08   | POOR → consider excluding
```

### 5c. Recommendations
Based on calibration analysis:
- Which cities to add to underperforming_cities_exclude?
- Which model (GFS/ECMWF/ICON) performs best per city?
- Is the ensemble better than any single model?

---

## Final Report

```
=== OVERNIGHT BACKTEST REPORT ===

Data:
  Forecast rows backfilled: <N>
  Settlement rows backfilled: <N>
  Date range: <start> to <end>
  Cities covered: <N>

Baseline Performance (current params):
  Trades: <N>
  Win rate: <X>%
  Total PnL: $<X>
  Brier score: <X>
  Sharpe ratio: <X>

Top 3 Most Impactful Parameters:
  1. <param>: current=<X>, optimal=<Y>, PnL impact=+$<Z>
  2. <param>: current=<X>, optimal=<Y>, PnL impact=+$<Z>
  3. <param>: current=<X>, optimal=<Y>, PnL impact=+$<Z>

Recommended Changes (walk-forward validated):
  <param>: <old> → <new>
  <param>: <old> → <new>

Cities to Consider Excluding:
  <city>: Brier=<X>, Bias=<X>

Commits: <list>
Files created: <list>
```
