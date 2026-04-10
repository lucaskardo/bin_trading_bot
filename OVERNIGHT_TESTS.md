# Overnight Task: Comprehensive Test Suite Expansion

You have all night. Be thorough. Write tests for every critical path in the
weather trading bot. The goal: if any test fails, it means the bot would
lose real money. No rushing, no shortcuts.

## Rules
- Follow CLAUDE.md mandatory verification after every file change
- Run the full suite after each new test file to catch regressions
- If you find actual bugs while writing tests, FIX THEM (commit separately)
- Do NOT touch the running paper loop (PID in data/loop.pid) — it must keep running
- Do NOT reset or modify data/bot.db
- Commit after each completed test file with a descriptive message
- Push to origin/main after each commit

## Phase 1: Audit Existing Coverage

```bash
# What do we have?
python3 -m pytest tests/ -q --ignore=tests/test_ensemble_segments.py --co 2>&1 | tail -30
find tests/ -name "*.py" | sort
wc -l tests/*.py

# What's NOT covered?
find . -path ./venv -prune -o -name "*.py" -print | grep -v __pycache__ | grep -v tests/ | sort
```

Map every production module to its test coverage. Identify gaps. Prioritize
by blast radius (what causes money loss if wrong).

## Phase 2: Critical Path Tests (HIGH PRIORITY)

### 2a. compute_fair_value() — the money function
File: `tests/test_fair_value_comprehensive.py`

Test EVERY branch:
- above/below/band market types
- Celsius vs Fahrenheit inputs (verify no double-conversion)
- temp_scaling_T effect on probabilities
- Edge cases: threshold == consensus, std == 0, NaN inputs
- Multiple forecasts (ensemble averaging)
- Stale vs fresh forecasts (as_of_time filtering)
- Agreement bonus when models agree
- lead_time effect on uncertainty
- Return value structure (fair_value, consensus, std, n)
- Verify probabilities are always in [0.01, 0.99]
- Band markets: both thresholds, narrow vs wide bands
- Compare against hand-calculated expected values for 3-4 cases

### 2b. Entry signal generation
File: `tests/test_entry_signals_comprehensive.py`

- Signal generated when edge > min_edge
- No signal when edge < min_edge
- Side selection (YES vs NO) based on fair_value vs market_price
- Bracket distance filtering
- Skip same-day markets
- Dedup: no duplicate ticker signals in same cycle
- Market price caps (0.85 side-aware cap)
- Kelly sizing calculation
- Signal fields are all populated correctly

### 2c. Exit logic
File: `tests/test_exit_logic_comprehensive.py`

- Convergence exit: fair_value approaches entry_price
- Reversal exit: fair_value flips against position
- Stale data exit: no fresh forecast available
- Pre-settlement exit: approaching settlement time
- Hold when position is still good
- Exit price calculation
- PnL computation on exit (YES side, NO side, fees)

### 2d. Risk guards
File: `tests/test_risk_guards_comprehensive.py`

- Daily loss limit: blocks trades when hit, allows when under
- City position count: blocks when city has too many positions
- City exposure: blocks when dollar exposure too high
- Portfolio VaR: blocks when VaR limit exceeded
- Each guard returns correct exception type
- Guards don't block when limits aren't hit
- Edge case: exactly at limit (should block)
- Multiple guards composed (all must pass)

### 2e. Order execution flow
File: `tests/test_order_execution_comprehensive.py`

- PaperExecutor: fill simulation, slippage model
- Order creates position in DB with status='OPENED'
- Bankroll deducted on entry
- Bankroll credited on exit
- Partial fills handled correctly
- Fee calculation (Polymarket 2% of winnings)
- Portfolio table updated (total_trades, total_pnl)
- Rejected orders persisted with reason
- Position fields (entry_price, quantity, side, city, ticker)

### 2f. Brain orchestration
File: `tests/test_brain_orchestration.py`

- Full cycle: fetch → forecast → signal → execute → exit check
- No trades when no edge found
- Multiple signals in one cycle, only best executed
- Risk guard integration (trade blocked → no position created)
- PnL booking on exit updates portfolio
- Cash accounting: bankroll tracks all deductions correctly
- Idempotency: running same cycle twice doesn't double-trade

## Phase 3: Data Pipeline Tests (MEDIUM PRIORITY)

### 3a. Market parsing
File: `tests/test_market_parsing_comprehensive.py`

- Parse all 34 city name patterns from Polymarket tickers
- above/below/band market type detection
- Threshold extraction (°F values)
- Target date extraction
- Celsius detection and conversion
- Invalid/unparseable tickers rejected gracefully
- Token ID extraction (yes_token_id, no_token_id)

### 3b. Forecast fetching and caching
File: `tests/test_forecast_pipeline.py`

- Forecast dedup (UNIQUE constraint)
- Caching: same request doesn't re-fetch
- Model routing: GFS, ECMWF, ICON, AROME for IST/ANK
- Ensemble endpoint vs forecast endpoint
- Run ID parsing (00Z/12Z for ECMWF)
- Staleness detection (publish_time based)
- Celsius auto-detection in API response

### 3c. Settlement and bias learning
File: `tests/test_settlement_pipeline.py`

- learn_biases() with cutoff_date
- learn_fine_biases() with cutoff_date
- Bias application in fair value calculation
- Settlement resolution (IEM fallback when NOAA missing)
- Position settlement and PnL calculation

### 3d. Orderbook and VWAP
File: `tests/test_orderbook_comprehensive.py`

- VWAP calculation with realistic orderbook
- Depth estimation
- Empty orderbook handling
- Polymarket fee formula (2% of winnings)
- Spread calculation
- Orderbook with single level vs multiple levels

## Phase 4: Integration Tests (MEDIUM PRIORITY)

### 4a. End-to-end paper cycle
File: `tests/test_e2e_paper_cycle.py`

- Mock API responses (markets, forecasts, orderbooks)
- Run a complete cycle start to finish
- Verify DB state after cycle (positions, portfolio, forecasts)
- Verify no network calls leak through mocks
- Test with multiple cities having edge simultaneously

### 4b. Database integrity
File: `tests/test_database_integrity.py`

- Portfolio table is always id=1 (singleton)
- Position status transitions: OPENED → CLOSED, OPENED → SETTLED
- No orphaned positions (every OPENED has valid ticker)
- Bankroll never negative
- Indexes exist for performance-critical queries
- Schema migrations don't break existing data
- Concurrent access (fcntl locking works)

### 4c. CLI commands
File: `tests/test_cli_commands.py`

- --status runs without error
- --city-stats runs without error
- --calibrate runs without error
- --paper single cycle completes
- Process locking (second instance exits cleanly)

## Phase 5: Edge Cases and Regression Tests

### 5a. Known bug regressions
File: `tests/test_regressions.py`

- current_price=0.0 is valid (not falsy)
- Celsius double-conversion doesn't happen
- entry_price uses fill_price not signal price
- cash_available = bankroll (no double-count)
- Position status is 'OPENED' not 'OPEN'
- ECMWF run_id is 00Z/12Z only
- Forecast dedup doesn't crash on duplicate insert
- Skip same-day markets works

### 5b. Boundary conditions
File: `tests/test_boundary_conditions.py`

- Market price = 0.0 (valid)
- Market price = 1.0 (valid)
- Fair value = 0.01 (minimum clamp)
- Fair value = 0.99 (maximum clamp)
- Temperature = 0°F exactly on threshold
- Empty market list (no markets available)
- All forecasts stale (nothing fresh)
- Bankroll = 0 (can't trade)
- Daily loss limit already hit at cycle start

## Execution Strategy

1. Start with Phase 1 (audit) — understand what exists
2. Do Phase 2 in order (2a through 2f) — these are the money tests
3. Move to Phase 3, then 4, then 5
4. After each test file: run full suite, commit, push
5. If you find a bug: fix it in a SEPARATE commit before the test commit
6. If a test is complex, write it incrementally (outline → fill in → verify)
7. Track progress: after each phase, print summary of tests added

## Final Report

When done (or when you run out of things to test), print:
```
=== OVERNIGHT TEST REPORT ===
Tests before: <N>
Tests after: <N>
New test files: <list>
Bugs found and fixed: <list or "none">
Coverage gaps remaining: <list>
All tests passing: YES/NO
Commits made: <list of hashes>
```
