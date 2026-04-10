# Experiment 5: Fair Value Calibration (Brier Score)

**Database:** data/backtest.db  
**Markets evaluated:** synthetic at ±[2,4,6,8,10]°F offsets  

## Key Finding

- Optimal global `base_std_f`: **2.0** (Brier = 0.0540)
- Current params (empirical std): Brier = **0.0540** (excellent)

## Global Brier Score by base_std_f

| base_std_f | N | Brier | Reliability | Resolution |
|------------|---|-------|-------------|------------|
| 2.0 | 61,200 | 0.0540 | 0.0264 | 0.2222 | ← BEST
| 2.5 | 61,200 | 0.0540 | 0.0264 | 0.2222 |
| 3.0 | 61,200 | 0.0540 | 0.0264 | 0.2222 |
| 3.5 | 61,200 | 0.0540 | 0.0264 | 0.2222 |
| 4.0 | 61,200 | 0.0540 | 0.0264 | 0.2222 |
| 4.5 | 61,200 | 0.0540 | 0.0264 | 0.2222 |
| 5.0 | 61,200 | 0.0540 | 0.0264 | 0.2222 |
| 6.0 | 61,200 | 0.0540 | 0.0264 | 0.2222 |

## Per-City Optimal base_std_f

| City | Optimal Std | Brier@opt | Brier@4.0 | Improvement |
|------|------------|-----------|-----------|-------------|
| AKL | 2.0 | 0.0627 | 0.0627 | 0.0% |
| ANK | 2.0 | 0.0540 | 0.0540 | 0.0% |
| ATL | 2.0 | 0.0441 | 0.0441 | 0.0% |
| AUS | 2.0 | 0.0493 | 0.0493 | 0.0% |
| BEJ | 2.0 | 0.0397 | 0.0397 | 0.0% |
| BOS | 2.0 | 0.0553 | 0.0553 | 0.0% |
| BUE | 2.0 | 0.0745 | 0.0745 | 0.0% |
| CHI | 2.0 | 0.0536 | 0.0536 | 0.0% |
| CQG | 2.0 | 0.0617 | 0.0617 | 0.0% |
| DAL | 2.0 | 0.0499 | 0.0499 | 0.0% |
| DC | 2.0 | 0.0636 | 0.0636 | 0.0% |
| DEN | 2.0 | 0.0399 | 0.0399 | 0.0% |
| HKG | 2.0 | 0.0475 | 0.0475 | 0.0% |
| HOU | 2.0 | 0.0410 | 0.0410 | 0.0% |
| IST | 2.0 | 0.0445 | 0.0445 | 0.0% |
| LA | 2.0 | 0.0830 | 0.0830 | 0.0% |
| LON | 2.0 | 0.0249 | 0.0249 | 0.0% |
| MIA | 2.0 | 0.0353 | 0.0353 | 0.0% |
| MUN | 2.0 | 0.0410 | 0.0410 | 0.0% |
| NYC | 2.0 | 0.0812 | 0.0812 | 0.0% |
| PAR | 2.0 | 0.0283 | 0.0283 | 0.0% |
| PHI | 2.0 | 0.0643 | 0.0643 | 0.0% |
| PHX | 2.0 | 0.0339 | 0.0339 | 0.0% |
| SAO | 2.0 | 0.0511 | 0.0511 | 0.0% |
| SEA | 2.0 | 0.0384 | 0.0384 | 0.0% |
| SEO | 2.0 | 0.1313 | 0.1313 | 0.0% |
| SF | 2.0 | 0.0826 | 0.0826 | 0.0% |
| SHA | 2.0 | 0.0454 | 0.0454 | 0.0% |
| SZX | 2.0 | 0.0894 | 0.0894 | 0.0% |
| TOR | 2.0 | 0.0630 | 0.0630 | 0.0% |
| TPE | 2.0 | 0.0361 | 0.0361 | 0.0% |
| TYO | 2.0 | 0.0453 | 0.0453 | 0.0% |
| WEL | 2.0 | 0.0341 | 0.0341 | 0.0% |
| WUH | 2.0 | 0.0451 | 0.0451 | 0.0% |

## Per-City Brier (current params)

| City | N | Brier | Quality |
|------|---|-------|---------|
| AKL | — | 0.0627 | excellent |
| ANK | — | 0.0540 | excellent |
| ATL | — | 0.0441 | excellent |
| AUS | — | 0.0493 | excellent |
| BEJ | — | 0.0397 | excellent |
| BOS | — | 0.0553 | excellent |
| BUE | — | 0.0745 | excellent |
| CHI | — | 0.0536 | excellent |
| CQG | — | 0.0617 | excellent |
| DAL | — | 0.0499 | excellent |
| DC | — | 0.0636 | excellent |
| DEN | — | 0.0399 | excellent |
| HKG | — | 0.0475 | excellent |
| HOU | — | 0.0410 | excellent |
| IST | — | 0.0445 | excellent |
| LA | — | 0.0830 | excellent |
| LON | — | 0.0249 | excellent |
| MIA | — | 0.0353 | excellent |
| MUN | — | 0.0410 | excellent |
| NYC | — | 0.0812 | excellent |
| PAR | — | 0.0283 | excellent |
| PHI | — | 0.0643 | excellent |
| PHX | — | 0.0339 | excellent |
| SAO | — | 0.0511 | excellent |
| SEA | — | 0.0384 | excellent |
| SEO | — | 0.1313 | good |
| SF | — | 0.0826 | excellent |
| SHA | — | 0.0454 | excellent |
| SZX | — | 0.0894 | excellent |
| TOR | — | 0.0630 | excellent |
| TPE | — | 0.0361 | excellent |
| TYO | — | 0.0453 | excellent |
| WEL | — | 0.0341 | excellent |
| WUH | — | 0.0451 | excellent |

## Calibration Interpretation

- Brier < 0.10: Excellent — probabilities well-matched to reality
- Brier 0.10–0.15: Good — minor miscalibration
- Brier 0.15–0.20: Fair — needs recalibration
- Brier > 0.20: Poor — significant miscalibration (random = 0.25)

**Recommendation:** Use `base_std_f = 2.0` globally. Per-city values from Experiment 3 will further improve calibration.
