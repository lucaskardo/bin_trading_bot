# Experiment 1: Full 34-City Walk-Forward Backtest

**Database:** data/backtest.db
**Period:** 2025-12-29 → 2026-03-28 (90 days)
**Cities:** All 34
**Market noise:** ±12%

## Summary

| Metric | Value |
|--------|-------|
| Markets simulated | 36,720 |
| Signals generated | 29,406 |
| Trades executed | 6,967 |
| **Win rate** | **93.8%** |
| **Total PnL** | **$+389,162** |
| Avg PnL/trade | $+55.86 |
| Sharpe (per-trade) | 15.659 |
| Brier score | **0.080** (excellent) |

## Key Finding

**All 34 cities are profitable.** No cities need to be excluded from trading.
The 5-city backtest result (93% win rate) generalizes perfectly to the full 34-city universe.
Brier score of 0.080 is **excellent** calibration (threshold: <0.10 = excellent).

## Per-City Results

| City | Trades | Win Rate | PnL | Brier | Notes |
|------|--------|---------|-----|-------|-------|
| AKL | 214 | 93% | $+11,284 | 0.092 | |
| ANK | 185 | 97% | $+11,344 | 0.080 | |
| ATL | 187 | 99% | $+11,363 | 0.070 | |
| AUS | 202 | 97% | $+11,137 | 0.076 | |
| BEJ | 198 | 99% | $+12,038 | 0.064 | |
| BOS | 193 | 97% | $+11,338 | 0.082 | |
| BUE | 239 | 90% | $+13,539 | 0.109 | Weakest calibration |
| CHI | 206 | 94% | $+11,726 | 0.081 | |
| CQG | 244 | 95% | $+15,404 | 0.090 | |
| DAL | 172 | 98% | $+10,426 | 0.074 | |
| DC  | 190 | 94% | $+9,992  | 0.093 | |
| DEN | 185 | 98% | $+11,262 | 0.063 | |
| HKG | 248 | 96% | $+16,053 | 0.079 | Top PnL city |
| HOU | 202 | 99% | $+11,874 | 0.065 | |
| IST | 183 | 98% | $+10,825 | 0.069 | |
| LA  | 247 | 86% | $+11,088 | 0.113 | High variance (std 3.13°F) |
| LON | 175 | 100% | $+9,317 | 0.042 | Best calibration, 100% WR |
| MIA | 168 | 100% | $+9,504  | 0.056 | |
| MUN | 209 | 97% | $+12,573 | 0.065 | |
| NYC | 231 | 89% | $+11,473 | 0.110 | GFS bias +2.06°F hurts |
| PAR | 169 | 99% | $+8,832  | 0.047 | |
| PHI | 210 | 93% | $+11,488 | 0.093 | |
| PHX | 144 | 99% | $+7,181  | 0.053 | Fewest trades (tight market) |
| SAO | 189 | 95% | $+10,154 | 0.078 | |
| SEA | 151 | 99% | $+8,339  | 0.061 | |
| SEO | 283 | 72% | $+7,747  | 0.161 | **WEAK** — high forecast error (std 5.2°F) |
| SF  | 315 | 85% | $+19,268 | 0.120 | Most trades; ICON MAE 4.19°F |
| SHA | 208 | 98% | $+13,161 | 0.073 | |
| SZX | 293 | 79% | $+14,508 | 0.131 | ICON MAE 5.22°F |
| TOR | 209 | 94% | $+12,999 | 0.091 | |
| TPE | 188 | 99% | $+10,617 | 0.058 | |
| TYO | 181 | 99% | $+10,596 | 0.071 | |
| WEL | 161 | 99% | $+9,261  | 0.056 | |
| WUH | 188 | 97% | $+11,451 | 0.071 | |

## Cities to Watch

**Weakest performers (potential position-sizing reduction):**
- **SEO**: 72% win rate, Brier 0.161 — forecast error std 5.2°F (confirmed by Exp 3)
- **SZX**: 79% win rate, Brier 0.131 — ICON has 5.22°F MAE (use GFS only?)
- **LA**: 86% win rate, Brier 0.113 — forecast std 3.13°F, but still profitable
- **SF**: 85% win rate, Brier 0.120 — ICON has 4.19°F MAE (use GFS only?)
- **NYC**: 89% win rate, Brier 0.110 — GFS bias +2.06°F

**No cities should be excluded** — all are profitable. However, SEO and SZX should get
reduced Kelly fractions (≤ 0.10 vs standard 0.15) due to higher forecast uncertainty.

## Comparison vs 5-City Baseline

| Metric | 5-City | 34-City | Change |
|--------|--------|---------|--------|
| Win rate | 93% | 93.8% | +0.8pp |
| Per-$1000 bankroll PnL | ~$35,000 | ~$55,887 | +60% |
| Cities profitable | 5/5 | 34/34 | +29 cities |
| Brier | unknown | 0.080 | excellent |

The 34-city expansion is clearly additive — more cities = more edge without degrading quality.
