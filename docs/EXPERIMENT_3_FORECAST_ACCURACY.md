# Experiment 3: Forecast Accuracy Audit

**Database:** data/backtest.db  
**Coverage:** 34 cities × 90 days (Dec 29, 2025 – Mar 28, 2026)  
**Models:** gfs_seamless, icon_seamless  

## Key Finding

Global empirical forecast std: **2.594°F** (MAE: 1.835°F)  
Current `base_std_f = 4.0` — SLIGHTLY HIGH

## Model Accuracy

| Model | N | Mean Bias | MAE | RMSE | Std |
|-------|---|-----------|-----|------|-----|
| gfs_seamless | 3,060 | +0.308°F | 1.890°F | 2.672°F | 2.654°F |
| icon_seamless | 3,060 | -0.165°F | 1.781°F | 2.515°F | 2.510°F |

## Per-City Accuracy

| City | N | Mean Bias | MAE | RMSE | Std | Rec. base_std_f | Flag |
|------|---|-----------|-----|------|-----|-----------------|------|
| AKL | 180 | -1.675°F | 2.097°F | 2.705°F | 2.124°F | **2.12** |  |
| ANK | 180 | -1.495°F | 1.773°F | 2.316°F | 1.769°F | **1.77** |  |
| ATL | 180 | +0.483°F | 1.463°F | 1.967°F | 1.906°F | **1.91** |  |
| AUS | 180 | +1.154°F | 1.730°F | 2.185°F | 1.855°F | **1.85** |  |
| BEJ | 180 | +0.410°F | 1.408°F | 1.766°F | 1.717°F | **1.72** |  |
| BOS | 180 | +0.947°F | 1.821°F | 2.375°F | 2.178°F | **2.18** |  |
| BUE | 180 | +2.159°F | 2.679°F | 3.447°F | 2.687°F | **2.69** |  |
| CHI | 180 | +1.125°F | 1.793°F | 2.364°F | 2.079°F | **2.08** |  |
| CQG | 180 | -1.139°F | 1.933°F | 2.697°F | 2.445°F | **2.44** |  |
| DAL | 180 | +1.039°F | 1.543°F | 2.200°F | 1.939°F | **1.94** |  |
| DC | 180 | +0.942°F | 2.122°F | 2.698°F | 2.528°F | **2.53** |  |
| DEN | 180 | +0.138°F | 1.332°F | 1.773°F | 1.768°F | **1.77** |  |
| HKG | 180 | -0.329°F | 1.825°F | 2.194°F | 2.169°F | **2.17** |  |
| HOU | 180 | +0.796°F | 1.406°F | 1.804°F | 1.619°F | **1.62** |  |
| IST | 180 | -1.315°F | 1.573°F | 1.979°F | 1.480°F | **1.50** |  |
| LA | 180 | +1.496°F | 2.698°F | 3.467°F | 3.128°F | **3.13** |  |
| LON | 180 | +0.186°F | 0.850°F | 1.169°F | 1.154°F | **1.50** |  |
| MIA | 180 | +0.801°F | 1.235°F | 1.593°F | 1.377°F | **1.50** |  |
| MUN | 180 | -0.499°F | 1.357°F | 1.876°F | 1.809°F | **1.81** |  |
| NYC | 180 | +2.063°F | 2.643°F | 3.428°F | 2.738°F | **2.74** |  |
| PAR | 180 | +0.512°F | 1.052°F | 1.311°F | 1.207°F | **1.50** |  |
| PHI | 180 | +1.071°F | 2.175°F | 2.738°F | 2.520°F | **2.52** |  |
| PHX | 180 | +1.117°F | 1.203°F | 1.503°F | 1.005°F | **1.50** |  |
| SAO | 180 | +0.442°F | 1.698°F | 2.282°F | 2.239°F | **2.24** |  |
| SEA | 180 | -0.496°F | 1.356°F | 1.723°F | 1.650°F | **1.65** |  |
| SEO | 180 | -3.036°F | 4.588°F | 6.021°F | 5.200°F | **5.20** | WARN |
| SF | 180 | -1.223°F | 2.707°F | 4.167°F | 3.983°F | **3.98** |  |
| SHA | 180 | -0.997°F | 1.645°F | 2.046°F | 1.787°F | **1.79** |  |
| SZX | 180 | -2.272°F | 3.274°F | 4.231°F | 3.569°F | **3.57** |  |
| TOR | 180 | +0.275°F | 1.925°F | 2.731°F | 2.717°F | **2.72** |  |
| TPE | 180 | +0.099°F | 1.215°F | 1.584°F | 1.581°F | **1.58** |  |
| TYO | 180 | +0.483°F | 1.547°F | 1.979°F | 1.919°F | **1.92** |  |
| WEL | 180 | -0.030°F | 1.208°F | 1.545°F | 1.545°F | **1.54** |  |
| WUH | 180 | -0.792°F | 1.524°F | 2.013°F | 1.850°F | **1.85** |  |

## Seasonal Accuracy

| Season | N | Mean Bias | MAE | RMSE |
|--------|---|-----------|-----|------|
| DJF | 4,216 | +0.219°F | 1.750°F | 2.407°F |
| MAM | 1,904 | -0.254°F | 2.024°F | 2.968°F |

## Temperature Regime Accuracy

| Regime | N | Mean Bias | MAE | RMSE |
|--------|---|-----------|-----|------|
| cold (<40°F) | 960 | +0.975°F | 1.833°F | 2.507°F |
| cool (40–60°F) | 2,250 | -0.282°F | 1.712°F | 2.377°F |
| hot (>80°F) | 650 | +0.431°F | 1.908°F | 2.958°F |
| moderate (60–80°F) | 2,260 | -0.063°F | 1.938°F | 2.725°F |

## Recommended Per-City base_std_f

```python
CITY_BASE_STD_F = {
    "AKL": 2.12,
    "ANK": 1.77,
    "ATL": 1.91,
    "AUS": 1.85,
    "BEJ": 1.72,
    "BOS": 2.18,
    "BUE": 2.69,
    "CHI": 2.08,
    "CQG": 2.44,
    "DAL": 1.94,
    "DC": 2.53,
    "DEN": 1.77,
    "HKG": 2.17,
    "HOU": 1.62,
    "IST": 1.50,
    "LA": 3.13,
    "LON": 1.50,
    "MIA": 1.50,
    "MUN": 1.81,
    "NYC": 2.74,
    "PAR": 1.50,
    "PHI": 2.52,
    "PHX": 1.50,
    "SAO": 2.24,
    "SEA": 1.65,
    "SEO": 5.20,
    "SF": 3.98,
    "SHA": 1.79,
    "SZX": 3.57,
    "TOR": 2.72,
    "TPE": 1.58,
    "TYO": 1.92,
    "WEL": 1.54,
    "WUH": 1.85,
}
```

**WARN** (MAE > 4°F): SEO


## Actionable Recommendations

- Cities where 4.0 is TOO HIGH (>4.0 but empirical < 3.5, so model over-estimates uncertainty): AKL, ANK, ATL, AUS, BEJ, BOS, BUE, CHI, CQG, DAL, DC, DEN, HKG, HOU, IST, LA, LON, MIA, MUN, NYC, PAR, PHI, PHX, SAO, SEA, SHA, TOR, TPE, TYO, WEL, WUH
- Cities where 4.0 is TOO LOW (empirical > 5.0): SEO
- Cities where 4.0 is approximately correct (3.5–5.0): 2 cities

The single highest-impact change: replace global `base_std_f=4.0` with per-city values via `CITY_BASE_STD_F` lookup in `empirical_std_f()`.
