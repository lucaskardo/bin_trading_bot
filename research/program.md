# weather-bot autoresearch

This is an experiment to have Claude Code do its own trading strategy research.
Modeled on github.com/karpathy/autoresearch.

## Setup

1. **Agree on a run tag**: propose a tag based on today's date (e.g. `apr1`). Branch `karpathy/<tag>` must not exist.
2. **Create the branch**: `git checkout -b karpathy/<tag>` from current main.
3. **Read the in-scope files**:
   - `CLAUDE.md` — repository architecture
   - `shared/params.py` — tuneable parameters. YOU MODIFY THIS.
   - `strategies/value_entry.py` — strategy logic. YOU MODIFY THIS.
   - `scripts/backtest.py` — evaluation harness. READ-ONLY.
   - `core/forecaster.py` — fair value computation. READ-ONLY.
   - `data/karpathy_results.tsv` — past experiments
   - `data/learning_state.md` — validated changes and live performance from paper trading (if exists)
4. **Run baseline**: `python3 scripts/backtest.py > run.log 2>&1`
5. **Extract**: `grep "Avg PnL/trade\|Win rate\|Second half" run.log`
6. **Initialize**: Create `data/karpathy_results.tsv` with header if missing:
   `echo -e "commit\tavg_pnl_2nd\ttrades_2nd\twin_rate_2nd\ttotal_pnl\tstatus\tdescription" > data/karpathy_results.tsv`
7. **Confirm and go**.

## What you CAN modify
- `shared/params.py` — any numeric parameter, add new parameters
- `strategies/value_entry.py` — EVERYTHING: CORE_CITIES, _CITY_MAE_PENALTY, price bucket thresholds, market type filters, disagreement logic, basket logic, convergence exits, signal generation structure, new filters, seasonal adjustments

## What you CANNOT modify
- `scripts/backtest.py` — fixed evaluation harness. NEVER TOUCH.
- `scripts/backfill.py`, `core/forecaster.py`, `strategy_router/`, database files
- Do NOT install new packages

## The metric
**Primary: avg_pnl_per_trade on walk-forward SECOND HALF only.**
Extract: `grep "Second half" run.log`
Output: `Second half (2025-08-24 to 2026-03-30): 733t  88% win  $+102.23`
Compute: avg_pnl = pnl / trades (e.g. 102.23 / 733 = 0.1395)

**Safety gates (ALL must pass):**
- 2nd half PnL > 0
- 2nd half avg_pnl > baseline
- total trades >= 100
- win rate >= 50%

## Logging
Log to `data/karpathy_results.tsv` (tab-separated):
commit    avg_pnl_2nd    trades_2nd    win_rate_2nd    total_pnl    status    description
a1b2c3d    0.2500    220    0.94    111.35    keep    baseline

## The experiment loop

LOOP FOREVER:
1. Read current code, results.tsv, what's been tried
2. Form a hypothesis about what might improve the strategy
3. Make the change in params.py or value_entry.py
4. `git commit -am "experiment: <description>"`
5. `python3 scripts/backtest.py > run.log 2>&1`
6. `grep "Second half\|Avg PnL\|Win rate\|Markets eval" run.log`
7. If empty: crashed. `tail -30 run.log`. Fix if trivial, skip if broken.
8. Log to results.tsv
9. If improved AND gates pass: KEEP. Update baseline.
10. If not: `git reset --hard HEAD~1`
11. GOTO 1

## Simplicity criterion
- Small improvement + ugly complexity = probably not worth it
- Removing code + equal results = DEFINITELY keep
- Large improvement + reasonable complexity = keep

## Research directions

### Tier 1: High-probability
- City-specific base_std_f (NYC MAE=1.9, DEN MAE=5.1 — one global std treats them the same)
- Seasonal adjustment (winter forecasts have higher error)
- Remove convergence exit (sweep showed it barely matters)
- Kelly fraction tuning (0.3 vs 0.5 vs 0.7)

### Tier 2: Novel ideas
- Model-specific confidence (weight ECMWF higher than GFS)
- Forecast agreement as sizing signal (not just threshold)
- Day-of-week effect (Friday→Monday markets may be staler)
- Inverse-MAE basket weighting
- Edge decay curve shape

### Tier 3: Structural
- Separate above/band min_edge
- Climate-zone city grouping
- Price-dependent edge scaling
- Threshold distance as continuous multiplier

### Tier 4: Simplification tests
- Remove disagreement filter entirely
- Remove cheap_bucket_threshold
- Remove city MAE penalties
- Remove basket logic
- Use only 2 models instead of 3

## NEVER STOP
Do NOT ask the human. Run indefinitely. ~10s per experiment.
If stuck, try the OPPOSITE of what you last tried.
The human will wake up to results.tsv — make it a good research paper.
