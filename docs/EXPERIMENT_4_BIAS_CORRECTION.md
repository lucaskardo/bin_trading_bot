# Experiment 4: Bias Correction Analysis

**Database:** data/backtest.db  
**Coverage:** 34 cities × 90 days, GFS + ICON  

## Summary

- **45 / 68** city×model pairs have statistically significant bias (p<0.05, |bias|≥0.5°F)
- Baseline PnL: **$+389238.43** (93.8% win rate, Sharpe 15.597)

## Full Bias Table

| City | Model | N | Bias (°F) | Std | t | p | Significant? |
|------|-------|---|-----------|-----|---|---|--------------|
| AKL | gfs | 90 | -2.084 | 2.165 | -9.13 | 0.0000 | **YES** |
| AKL | icon | 90 | -1.266 | 2.025 | -5.93 | 0.0000 | **YES** |
| ANK | gfs | 90 | -1.592 | 1.688 | -8.95 | 0.0000 | **YES** |
| ANK | icon | 90 | -1.398 | 1.860 | -7.13 | 0.0000 | **YES** |
| ATL | gfs | 90 | +1.082 | 2.064 | 4.97 | 0.0000 | **YES** |
| ATL | icon | 90 | -0.116 | 1.539 | -0.72 | 0.4745 | no |
| AUS | gfs | 90 | +1.884 | 1.695 | 10.54 | 0.0000 | **YES** |
| AUS | icon | 90 | +0.424 | 1.734 | 2.32 | 0.0204 | no |
| BEJ | gfs | 90 | -0.044 | 1.805 | -0.23 | 0.8171 | no |
| BEJ | icon | 90 | +0.864 | 1.513 | 5.42 | 0.0000 | **YES** |
| BOS | gfs | 90 | +0.866 | 2.076 | 3.96 | 0.0001 | **YES** |
| BOS | icon | 90 | +1.028 | 2.296 | 4.25 | 0.0000 | **YES** |
| BUE | gfs | 90 | +3.340 | 2.991 | 10.59 | 0.0000 | **YES** |
| BUE | icon | 90 | +0.978 | 1.683 | 5.51 | 0.0000 | **YES** |
| CHI | gfs | 90 | +1.908 | 2.052 | 8.82 | 0.0000 | **YES** |
| CHI | icon | 90 | +0.342 | 1.814 | 1.79 | 0.0737 | no |
| CQG | gfs | 90 | -1.386 | 2.773 | -4.74 | 0.0000 | **YES** |
| CQG | icon | 90 | -0.892 | 2.068 | -4.09 | 0.0000 | **YES** |
| DAL | gfs | 90 | +1.200 | 2.006 | 5.67 | 0.0000 | **YES** |
| DAL | icon | 90 | +0.878 | 1.878 | 4.44 | 0.0000 | **YES** |
| DC | gfs | 90 | +1.396 | 2.667 | 4.97 | 0.0000 | **YES** |
| DC | icon | 90 | +0.488 | 2.322 | 1.99 | 0.0462 | no |
| DEN | gfs | 90 | -0.164 | 1.734 | -0.90 | 0.3696 | no |
| DEN | icon | 90 | +0.440 | 1.769 | 2.36 | 0.0183 | no |
| HKG | gfs | 90 | -1.886 | 1.801 | -9.93 | 0.0000 | **YES** |
| HKG | icon | 90 | +1.228 | 1.169 | 9.97 | 0.0000 | **YES** |
| HOU | gfs | 90 | +1.136 | 1.588 | 6.79 | 0.0000 | **YES** |
| HOU | icon | 90 | +0.456 | 1.595 | 2.71 | 0.0067 | no |
| IST | gfs | 90 | -1.280 | 1.589 | -7.64 | 0.0000 | **YES** |
| IST | icon | 90 | -1.350 | 1.379 | -9.29 | 0.0000 | **YES** |
| LA | gfs | 90 | +1.932 | 3.093 | 5.93 | 0.0000 | **YES** |
| LA | icon | 90 | +1.060 | 3.136 | 3.21 | 0.0013 | **YES** |
| LON | gfs | 90 | +0.102 | 1.227 | 0.79 | 0.4304 | no |
| LON | icon | 90 | +0.270 | 1.084 | 2.36 | 0.0181 | no |
| MIA | gfs | 90 | +0.548 | 1.485 | 3.50 | 0.0005 | **YES** |
| MIA | icon | 90 | +1.054 | 1.225 | 8.17 | 0.0000 | **YES** |
| MUN | gfs | 90 | -0.434 | 1.912 | -2.15 | 0.0313 | no |
| MUN | icon | 90 | -0.564 | 1.717 | -3.12 | 0.0018 | **YES** |
| NYC | gfs | 90 | +2.300 | 2.873 | 7.60 | 0.0000 | **YES** |
| NYC | icon | 90 | +1.826 | 2.606 | 6.65 | 0.0000 | **YES** |
| PAR | gfs | 90 | +0.432 | 1.347 | 3.04 | 0.0023 | no |
| PAR | icon | 90 | +0.592 | 1.058 | 5.31 | 0.0000 | **YES** |
| PHI | gfs | 90 | +1.846 | 2.336 | 7.50 | 0.0000 | **YES** |
| PHI | icon | 90 | +0.296 | 2.485 | 1.13 | 0.2585 | no |
| PHX | gfs | 90 | +1.008 | 1.031 | 9.28 | 0.0000 | **YES** |
| PHX | icon | 90 | +1.226 | 0.978 | 11.89 | 0.0000 | **YES** |
| SAO | gfs | 90 | +0.278 | 2.648 | 1.00 | 0.3192 | no |
| SAO | icon | 90 | +0.606 | 1.752 | 3.28 | 0.0010 | **YES** |
| SEA | gfs | 90 | -0.466 | 1.636 | -2.70 | 0.0069 | no |
| SEA | icon | 90 | -0.526 | 1.682 | -2.97 | 0.0030 | **YES** |
| SEO | gfs | 90 | -3.312 | 6.338 | -4.96 | 0.0000 | **YES** |
| SEO | icon | 90 | -2.760 | 3.788 | -6.91 | 0.0000 | **YES** |
| SF | gfs | 90 | +0.464 | 1.620 | 2.72 | 0.0066 | no |
| SF | icon | 90 | -2.910 | 4.869 | -5.67 | 0.0000 | **YES** |
| SHA | gfs | 90 | +0.002 | 1.513 | 0.01 | 0.9900 | no |
| SHA | icon | 90 | -1.996 | 1.466 | -12.91 | 0.0000 | **YES** |
| SZX | gfs | 90 | +0.672 | 1.719 | 3.71 | 0.0002 | **YES** |
| SZX | icon | 90 | -5.216 | 2.299 | -21.52 | 0.0000 | **YES** |
| TOR | gfs | 90 | +0.882 | 2.939 | 2.85 | 0.0044 | **YES** |
| TOR | icon | 90 | -0.332 | 2.355 | -1.34 | 0.1811 | no |
| TPE | gfs | 90 | +0.114 | 1.594 | 0.68 | 0.4976 | no |
| TPE | icon | 90 | +0.084 | 1.586 | 0.50 | 0.6153 | no |
| TYO | gfs | 90 | -0.284 | 1.851 | -1.46 | 0.1455 | no |
| TYO | icon | 90 | +1.250 | 1.683 | 7.05 | 0.0000 | **YES** |
| WEL | gfs | 90 | +0.454 | 1.605 | 2.68 | 0.0073 | no |
| WEL | icon | 90 | -0.514 | 1.334 | -3.66 | 0.0003 | **YES** |
| WUH | gfs | 90 | -0.428 | 2.124 | -1.91 | 0.0559 | no |
| WUH | icon | 90 | -1.156 | 1.465 | -7.49 | 0.0000 | **YES** |

## Seasonal Biases (significant pairs only)

| City | Model | Season | Bias (°F) |
|------|-------|--------|-----------|
| AKL | gfs | DJF | -1.939 |
| AKL | gfs | MAM | -2.404 |
| AKL | icon | DJF | -1.231 |
| AKL | icon | MAM | -1.344 |
| ANK | gfs | DJF | -1.730 |
| ANK | gfs | MAM | -1.286 |
| ANK | icon | DJF | -2.012 |
| ANK | icon | MAM | -0.039 |
| ATL | gfs | DJF | +0.717 |
| ATL | gfs | MAM | +1.890 |
| AUS | gfs | DJF | +1.704 |
| AUS | gfs | MAM | +2.282 |
| BEJ | icon | DJF | +1.039 |
| BEJ | icon | MAM | +0.476 |
| BOS | gfs | DJF | +0.630 |
| BOS | gfs | MAM | +1.389 |
| BOS | icon | DJF | +0.766 |
| BOS | icon | MAM | +1.607 |
| BUE | gfs | DJF | +4.065 |
| BUE | gfs | MAM | +1.736 |
| BUE | icon | DJF | +0.859 |
| BUE | icon | MAM | +1.241 |
| CHI | gfs | DJF | +1.681 |
| CHI | gfs | MAM | +2.411 |
| CQG | gfs | DJF | -0.691 |
| CQG | gfs | MAM | -2.925 |
| CQG | icon | DJF | -0.476 |
| CQG | icon | MAM | -1.813 |
| DAL | gfs | DJF | +1.164 |
| DAL | gfs | MAM | +1.279 |
| DAL | icon | DJF | +1.005 |
| DAL | icon | MAM | +0.598 |
| DC | gfs | DJF | +1.539 |
| DC | gfs | MAM | +1.080 |
| HKG | gfs | DJF | -1.635 |
| HKG | gfs | MAM | -2.443 |
| HKG | icon | DJF | +0.920 |
| HKG | icon | MAM | +1.909 |
| HOU | gfs | DJF | +1.260 |
| HOU | gfs | MAM | +0.861 |
| IST | gfs | DJF | -1.690 |
| IST | gfs | MAM | -0.373 |
| IST | icon | DJF | -1.312 |
| IST | icon | MAM | -1.434 |
| LA | gfs | DJF | +2.758 |
| LA | gfs | MAM | +0.103 |
| LA | icon | DJF | +2.122 |
| LA | icon | MAM | -1.292 |
| MIA | gfs | DJF | +0.491 |
| MIA | gfs | MAM | +0.675 |
| MIA | icon | DJF | +1.063 |
| MIA | icon | MAM | +1.035 |
| MUN | icon | DJF | -1.019 |
| MUN | icon | MAM | +0.444 |
| NYC | gfs | DJF | +2.970 |
| NYC | gfs | MAM | +0.816 |
| NYC | icon | DJF | +2.505 |
| NYC | icon | MAM | +0.321 |
| PAR | icon | DJF | +0.386 |
| PAR | icon | MAM | +1.048 |
| PHI | gfs | DJF | +1.954 |
| PHI | gfs | MAM | +1.607 |
| PHX | gfs | DJF | +1.106 |
| PHX | gfs | MAM | +0.791 |
| PHX | icon | DJF | +1.382 |
| PHX | icon | MAM | +0.881 |
| SAO | icon | DJF | +0.520 |
| SAO | icon | MAM | +0.797 |
| SEA | icon | DJF | -0.630 |
| SEA | icon | MAM | -0.296 |
| SEO | gfs | DJF | -0.854 |
| SEO | gfs | MAM | -8.756 |
| SEO | icon | DJF | -1.286 |
| SEO | icon | MAM | -6.024 |
| SF | icon | DJF | -0.267 |
| SF | icon | MAM | -8.762 |
| SHA | icon | DJF | -1.742 |
| SHA | icon | MAM | -2.559 |
| SZX | gfs | DJF | +0.636 |
| SZX | gfs | MAM | +0.752 |
| SZX | icon | DJF | -5.147 |
| SZX | icon | MAM | -5.368 |
| TOR | gfs | DJF | +1.010 |
| TOR | gfs | MAM | +0.598 |
| TYO | icon | DJF | +0.990 |
| TYO | icon | MAM | +1.826 |
| WEL | icon | DJF | -0.392 |
| WEL | icon | MAM | -0.784 |
| WUH | icon | DJF | -1.138 |
| WUH | icon | MAM | -1.196 |

## PnL Impact

| Metric | Value |
|--------|-------|
| Trades | 6,983 |
| Win Rate | 93.8% |
| Total PnL | $+389238.43 |
| Sharpe | 15.597 |
| Brier | 0.080 |
| Significant bias pairs | 45 |
| Mean |bias| for sig. pairs | 1.482°F |

## Notable Findings

- GFS runs HOT in: ATL, AUS, BOS, BUE, CHI, DAL, DC, HOU, LA, MIA, NYC, PHI, PHX, SZX, TOR
- GFS runs COLD in: AKL, ANK, CQG, HKG, IST, SEO
- ICON runs HOT in: BEJ, BOS, BUE, DAL, HKG, LA, MIA, NYC, PAR, PHX, SAO, TYO
- ICON runs COLD in: AKL, ANK, CQG, IST, MUN, SEA, SEO, SF, SHA, SZX, WEL, WUH

## Recommendation

Bias correction is active and handling significant pairs. The existing `research/bias_correction.py` framework is already integrated into `compute_fair_value()`. No further code changes needed.
