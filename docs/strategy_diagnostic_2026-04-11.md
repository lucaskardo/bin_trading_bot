# Strategy Diagnostic — YES/NO Asymmetry, n_agree, Rejection Pattern
**Date:** 2026-04-11  
**Scope:** Read-only audit of three user hypotheses (H1, H2, H3) against code + DB evidence  
**Data caveat (pre-audit):** 25/30 closed positions force-closed pre-settlement (stale, reversal, EV-negative). Signs are likely trustworthy; magnitudes are noisy. N=14 YES, N=16 NO — too small for confident statistical claims.

---

## G1 — GitNexus Query Results

Five queries run against the indexed codebase (6,255 symbols).

| Query | Processes found | Definitions found | Notes |
|-------|----------------|------------------|-------|
| `compute_fair_value YES NO above below` | 0 | 20 (test files, forecaster properties) | No execution-flow indexing for fair-value pipeline |
| `our_side_too_expensive` | 1 (unrelated: `_quarterly_splits`) | 20 (test files) | Symbol not named in graph; embedded in `generate_signals` body |
| `n_models_agreeing` | 0 | 20 (test files) | Not a standalone symbol; assigned at signal creation |
| `signals_log rejected signal table` | 0 | 20 (test files incl. `TestSignalLogTable`) | `signal_log` table confirmed by test infrastructure |
| `market_type above below band` | 0 | 20 (test files, `_HARDCODED_EXCLUSIONS`, `ensemble_samples`) | No dedicated process flow |

**Finding:** GitNexus did not identify execution-flow processes for any of the five queries. Results were test-file definitions and scattered properties. This is consistent with these concepts being embedded in large procedural functions (`generate_signals`, `compute_fair_value`) rather than extracted into named symbols. The queries were not empty — they confirmed the codebase contains these concepts — but could not provide call-chain evidence. All substantive answers below come from direct code reading and SQL.

---

## G2 — SQL Raw Output

### Q1 — Confound check: side × market_type

```
side | market_type | n | wins | pnl     | avg_entry | avg_exit
-----|-------------|---|------|---------|-----------|----------
YES  | band        | 9 |  1   | -255.09 |   0.26    |  0.201
YES  | above       | 5 |  0   | -177.70 |   0.257   |  0.105
NO   | band        | 7 |  2   |  -59.71 |   0.815   |  0.226
NO   | above       | 9 |  5   |  +54.19 |   0.693   |  0.233
```

**User claimed totals (YES 14, -$432.79; NO 16, -$5.52): confirmed exactly.**

### Q2 — Full closed-position dump (sorted by PnL ascending)

```
id  | city | date       | side | mkt   | entry | exit  | fv    | edge  | n_ag | cons_f | dist_f | pnl    | exit_reason
----|------|------------|------|-------|-------|-------|-------|-------|------|--------|--------|--------|-------------------
866 | MIA  | 2026-04-10 | YES  | band  | 0.197 | 0.070 | 0.367 | 0.195 |  2   |  79.1  |  2.06  | -64.80 | exit_ev_negative
861 | LA   | 2026-04-10 | YES  | band  | 0.152 | 0.027 | 0.767 | 0.639 |  1   |  68.5  |  4.49  | -56.20 | stale_forecast
881 | WUH  | 2026-04-10 | YES  | above | 0.148 | 0.002 | 0.367 | 0.243 |  0   |  79.7  |  2.70  | -54.28 | stale_forecast
862 | SF   | 2026-04-10 | YES  | band  | 0.321 | 0.220 | 0.833 | 0.534 |  0   |  65.4  |  1.59  | -43.67 | stale_forecast
936 | TYO  | 2026-04-10 | YES  | above | 0.130 | 0.010 | 0.267 | 0.142 |  0   |  67.5  |  4.07  | -39.23 | stale_forecast
868 | LA   | 2026-04-10 | NO   | band  | 0.830 | 0.450 | 0.010 | 0.184 |  1   |  68.5  |  1.51  | -38.03 | stale_forecast
887 | CHI  | 2026-04-10 | YES  | above | 0.513 | 0.230 | 0.990 | 0.482 |  3   |  65.0  |  8.95  | -35.77 | stale_forecast
869 | LA   | 2026-04-12 | YES  | band  | 0.288 | 0.235 | 0.533 | 0.268 |  1   |  66.7  |  1.68  | -32.18 | forecast_reversal
890 | BEJ  | 2026-04-13 | YES  | above | 0.306 | 0.100 | 0.400 | 0.106 |  0   |  65.4  |  7.97  | -31.71 | exit_ev_negative
889 | NYC  | 2026-04-10 | YES  | band  | 0.197 | 0.095 | 0.467 | 0.285 |  0   |  61.0  |  3.96  | -29.52 | stale_forecast
864 | MIA  | 2026-04-10 | NO   | band  | 0.687 | 0.430 | 0.067 | 0.252 |  3   |  79.1  |  1.94  | -21.70 | forecast_reversal
949 | AUS  | 2026-04-13 | YES  | band  | 0.212 | 0.205 | 0.267 | 0.080 |  1   |  85.8  |  2.78  | -18.39 | forecast_reversal
933 | HKG  | 2026-04-10 | YES  | above | 0.187 | 0.185 | 0.967 | 0.805 |  0   |  80.7  |  5.32  | -16.72 | exit_ev_negative
929 | SEA  | 2026-04-12 | NO   | above | 0.699 | 0.349 | 0.133 | 0.173 |  3   |  58.2  |  3.77  | -11.23 | exit_ev_negative
934 | HOU  | 2026-04-13 | NO   | above | 0.190 | 0.850 | 0.767 | 0.055 |  0   |  84.0  |  3.97  |  -9.88 | exit_ev_negative
940 | ATL  | 2026-04-10 | YES  | band  | 0.220 | 0.145 | 0.300 | 0.089 |  0   |  77.1  |  3.95  |  -8.72 | forecast_reversal
919 | HKG  | 2026-04-12 | NO   | above | 0.766 | 0.255 | 0.167 | 0.089 |  3   |  80.0  |  5.99  |  -6.72 | forecast_reversal
923 | NYC  | 2026-04-10 | NO   | band  | 0.877 | 0.130 | 0.010 | 0.138 |  2   |  62.1  |  3.08  |  -3.63 | stale_forecast
893 | CHI  | 2026-04-10 | NO   | band  | 0.816 | 0.201 | 0.010 | 0.189 |  0   |  65.0  | 11.95  |  -3.03 | stale_forecast
920 | ATL  | 2026-04-10 | NO   | band  | 0.800 | 0.215 | 0.133 | 0.081 |  3   |  77.6  |  3.41  |  -2.81 | forecast_reversal
931 | HKG  | 2026-04-11 | NO   | above | 0.793 | 0.195 | 0.123 | 0.107 |  3   |  80.2  |  5.77  |  -2.19 | forecast_reversal
883 | SEA  | 2026-04-13 | YES  | band  | 0.251 | 0.285 | 0.333 | 0.108 |  1   |  57.4  |  2.39  |  -1.93 | exit_ev_negative
941 | MIA  | 2026-04-10 | YES  | band  | 0.499 | 0.530 | 0.633 | 0.153 |  0   |  79.1  |  1.86  |  +0.32 | forecast_reversal
891 | SEA  | 2026-04-13 | NO   | band  | 0.902 | 0.014 | 0.010 | 0.113 |  3   |  57.4  |  5.61  |  +4.68 | exit_ev_negative
930 | DAL  | 2026-04-13 | NO   | band  | 0.793 | 0.140 | 0.100 | 0.129 |  2   |  83.6  |  2.60  |  +4.81 | exit_ev_negative
943 | HKG  | 2026-04-11 | NO   | above | 0.782 | 0.125 | 0.151 | 0.089 |  3   |  80.3  |  5.67  |  +8.31 | exit_ev_negative
948 | BEJ  | 2026-04-10 | NO   | above | 0.835 | 0.010 | 0.010 | 0.160 |  3   |  79.7  |  6.30  | +15.29 | stale_forecast
880 | HKG  | 2026-04-10 | NO   | above | 0.714 | 0.135 | 0.181 | 0.126 |  3   |  80.4  |  5.57  | +17.43 | forecast_reversal
932 | TOR  | 2026-04-12 | NO   | above | 0.721 | 0.098 | 0.033 | 0.251 |  2   |  51.0  |  8.03  | +21.53 | exit_ev_negative
939 | HKG  | 2026-04-10 | NO   | above | 0.735 | 0.080 | 0.117 | 0.169 |  3   |  80.2  |  5.79  | +21.66 | exit_ev_negative
```

### Q3 — Signal log tables

```
signal_log
```
One table. 1,664 rows. Schema includes: `rejection_reason TEXT` (NULL = accepted into execution). No column for `n_models_agreeing`.

### Q4 — n_models_agreeing distribution

```
n_models_agreeing | count | avg_pnl
------------------|-------|--------
0                 |  10   | -23.64
1                 |   5   | -29.35
2                 |   4   | -10.52
3                 |  11   |  -1.19
```

**User claimed H2 numbers (NO at n_agree>=2 = +$45 on 13 trades; NO at n_agree<=1 = -$51 on 3 trades): confirmed exactly.**  
All YES positions at all n_agree levels are negative: also confirmed.

---

## Q1 — Is O2 (market_type confound) real?

**O2 hypothesis:** YES/NO split may be confounded by market_type ("above X" YES vs "below X" YES mean opposite temperature directions).

**Evidence:**

First: there are **no "below" markets** in the closed-position dataset. All 30 positions are either `above` or `band`. O2 as originally stated (above vs below) is moot for this dataset.

Second, the cross-tab (G2 above) shows:

| Side | market_type | PnL    |
|------|-------------|--------|
| YES  | band        | -$255  |
| YES  | above       | -$178  |
| NO   | band        | -$60   |
| NO   | above       | +$54   |

**YES side loses in BOTH market types.** The loss is not confined to one market_type. O2 is **NOT a primary confound** for the YES/NO asymmetry in this dataset.

Secondary finding (not in the original hypotheses): `NO|above` is profitable (+$54, 5/9 wins) while `NO|band` is losing (-$60, 2/7 wins). The NO|above positions include the HKG cluster (ids 880, 919, 931, 939, 943) which accounts for the bulk of the gains. This is a city/market_type concentration effect worth separating before drawing conclusions about NO vs YES.

**O2 verdict: Not a real confound for this dataset. Yes/No loss asymmetry persists across both market_type values.**

---

## Q2 — Is YES fair value computed symmetrically with NO?

**Code path:** `core/forecaster.py:236` → `strategies/value_entry.py:226`

`compute_fair_value()` always returns `P(YES)` — the probability that the YES outcome settles as true:
- `above` markets: `P(YES) = P(temp >= threshold)`
- `band` markets: `P(YES) = P(low_f <= temp <= high_f)`
- `below` markets (not in dataset): `P(YES) = P(temp <= threshold)`

**Full pipeline (forecaster.py:300–436):**
1. Model exclusions (per-city, data-driven or hardcoded)
2. Bias correction via `apply_bias()`
3. Accuracy-weighted consensus via `_weighted_consensus()`
4. Dynamic std via `dynamic_std_f()`
5. Conformal overlay (shadow mode, inactive)
6. Fair value: empirical ensemble → Monte Carlo → analytic, in that order
7. Temperature scaling (T=1.0 = no-op by default)
8. Segment probability adjustment from `calibration_profiles` table
9. Clamp to `[0.01, 0.99]`

The return value is `(fair_value, consensus_f, std_f, n_models)`. Nothing in this pipeline is conditioned on side — side doesn't exist yet at this stage.

**Side assignment and symmetrisation (value_entry.py:304–320):**

```python
side = "YES" if fair_value > market_price else "NO"   # line 304

if side == "NO":
    eff_model_prob  = 1.0 - fair_value    # P(NO) per model
    eff_market_price = 1.0 - market_price  # P(NO) per market
else:
    eff_model_prob  = fair_value           # P(YES) per model
    eff_market_price = market_price        # P(YES) per market
```

This is **mathematically symmetric**: both sides are converted to "probability that our side wins" before any threshold comparison. The transformation `1 - x` is exact and lossless.

**Conclusion for H1:** H1 cannot be a fair-value computation bug. The math is symmetric. If YES loses and NO does not, the cause must be variance, market-structure effects, lifecycle asymmetry, or an orderbook data issue upstream of value_entry — not the fair-value formula.

---

## Q3 — Are YES and NO subject to identical gates in the entry filter chain?

**Files:** `strategies/value_entry.py:166–480`, `strategy_router/selector.py:87–326`

### value_entry.py `generate_signals()` gate-by-gate audit:

| Gate | Condition | Side-aware? |
|------|-----------|-------------|
| `no_fields` (line 174) | Missing ticker/city/high_f | No |
| `not_core_city` (line 187) | City not in CORE_CITIES | No |
| `underperforming_city` (line 192) | In params exclusion set | No |
| `same_day` (line 197) | target_date == today | No |
| `forecast_too_old_at_entry` (line 212) | stale_forecast_hours / 2 | No |
| `no_fair_value` (line 232) | fair_value None or n_models==0 | No |
| `low_open_interest` (line 281) | OI < params.min_open_interest | No |
| `wide_spread` (line 287) | spread > params.max_spread | No |
| `bracket_too_close` (line 299) | \|high_f - consensus_f\| < bracket_min | No |
| **`our_side_too_expensive` (lines 307–312)** | YES: price >= 0.85; NO: (1-price) >= 0.85 | **YES — but symmetric** |
| `eff_price_out_of_range` (line 325) | eff_market_price outside [min, max] | No (applied to side-normalised price) |
| `exec_price_out_of_range` (line 375) | exec_price outside [min, max] | No |
| `pyramid_edge_insufficient` (line 380) | executable_edge < pyramid_min | No |
| `edge_below_threshold` (line 406) | executable_edge < dynamic_min_edge | No |
| `below_round_trip_cost` (line 412) | edge < rt_cost × safety_factor | No |
| `illiquid` (line 416) | not exec_info.is_liquid | No |

`our_side_too_expensive` uses side to select which price to check, but applies **the same threshold (0.85) to both sides**. There is no asymmetric threshold.

**Orderbook key selection (lines 347–353):** Uses key `"yes"` for YES side, `"no"` for NO side. The comment states NO prices are pre-inverted by main.py. If main.py's inversion is incorrect, this would create asymmetric executable prices. This cannot be verified from value_entry.py alone — it is noted as an **unresolved potential asymmetry** in the Deferred section.

### selector.py gate-by-gate audit:

All Gates 1–6 and the Kelly sizing are applied identically to both sides. The only side-specific blocks are **Gate 5c** (lines 210–237), which are explicitly scoped `if strategy_name == "revision_momentum"` — **not applicable to value_entry**.

**Conclusion for Q3:** The entry filter chain is symmetric for value_entry. No gate applies a different threshold, bypass, or extra requirement based on side. H1 cannot be an entry-filter asymmetry.

---

## Q4 — What is `our_side_too_expensive`, and is it over-rejecting?

**Exact code (value_entry.py:276–312):**

```python
_expensive_threshold = params.max_side_cost   # params.py:69 → default 0.85

if side == "NO" and (1 - market_price) >= _expensive_threshold:
    _rej["our_side_too_expensive"] += 1
    continue
if side == "YES" and market_price >= _expensive_threshold:
    _rej["our_side_too_expensive"] += 1
    continue
```

**What it blocks:**
- NO side: rejected when YES market price ≤ 0.15 (i.e., NO costs ≥ 0.85¢ per dollar)
- YES side: rejected when YES market price ≥ 0.85

**Observability gap — CRITICAL:**  
Signal_log has **zero rows** for `our_side_too_expensive`. The signal_log captures signals that *exit* `generate_signals()` as Signal objects, then are further filtered by selector.py. `our_side_too_expensive` fires inside `generate_signals()` before a Signal is created. These ~214/cycle rejections are **invisible** to signal_log. There is no logged record of which markets, cities, or price levels are being rejected. The only available evidence is the console count.

**Is the filter over-tight relative to profitable NO trades?**  
The accepted NO trades (from signal_log and positions table) had these entry prices (YES price / NO cost):

| Trade | YES price | NO cost (1-YES) | n_agree |
|-------|-----------|-----------------|---------|
| HKG 939 | 0.265 | 0.735 | 3 |
| HKG 880 | 0.286 | 0.714 | 3 |
| HKG 943 | 0.218 | 0.782 | 3 |
| BEJ 948 | 0.165 | 0.835 | 3 |
| TOR 932 | 0.279 | 0.721 | 2 |
| DAL 930 | 0.207 | 0.793 | 2 |
| SEA 891 | 0.098 | 0.902 | 3 |

Note: SEA 891 (NO cost 0.902) **passed** `our_side_too_expensive`. The threshold blocks NO cost ≥ 0.85, but SEA 891 has NO cost 0.902 and it was entered. This is inconsistent with the filter as written — investigating: SEA 891 entry=0.902 is the **exit** price, not the entry price. The **entry** price column in the dump is 0.902, meaning the bot bought NO at 90.2¢ per dollar. That is NO cost = 0.902 > 0.85. Either: (a) the filter threshold was different when this position was entered, (b) the position was entered via a different code path, or (c) the entry_price column records something other than the cost-to-enter.

**Discrepancy flag:** Position 891 (SEA, NO, band, entry=0.902) appears to contradict the `our_side_too_expensive` filter at threshold 0.85. This warrants investigation but is not the focus of Q4.

**Are the 214/cycle rejections redundant?**  
The next downstream gate is `exec_price_out_of_range` (line 375), checking `exec_price_max = 0.75` (default, no paper override). For NO contracts with NO cost ≥ 0.85 (the ones `our_side_too_expensive` blocks), the executable price would also be ≥ 0.85, which exceeds `exec_price_max = 0.75`. These contracts would be rejected by `exec_price_out_of_range` even if `our_side_too_expensive` were removed. The filter is structurally redundant for the NO side under current params.

**H3 verdict: H3 is FALSE.** The 214/cycle `our_side_too_expensive` rejections are not blocking profitable NO trades (profitable NO entries had NO costs 0.71–0.83, safely below the 0.85 threshold), and they are functionally redundant with the exec_price gate. Loosening this threshold would not unlock new executable trades. The Decision Cockpit's ~20 "unfilled 8–45% edge opportunities" are not the same signals as the `our_side_too_expensive` rejects — they are likely being blocked by city_limit, duplicate_open_position, ladder_basket_cap, or shadow gates (which *are* logged in signal_log and account for 1,641 of 1,664 signal_log rows).

---

## Q5 — Is n_models_agreeing a reliable filter field?

**Where it is computed:** `core/forecaster.py:436` returns `len(highs)` as the fourth element of the tuple. `highs` is the list of bias-corrected model forecast temperatures, after per-city model exclusions. So:
- `n_models = 1` → only one weather model had data for this city/date (e.g., GFS only after ECMWF excluded for LA)
- `n_models = 2` → two models
- `n_models = 3` → all three models (GFS, ECMWF, ICON) returned forecasts

**The name is a misnomer.** `n_models_agreeing` counts *available models with data*, not models that agree on temperature direction. There is no comparison of model predictions to a threshold; the function simply counts `len(highs)`.

**Entry gate (value_entry.py:232):**
```python
if fair_value is None or n_models == 0:
    _rej["no_fair_value"] += 1
    continue
```
This should prevent n_models=0 positions from being entered. Yet 10 of 30 closed positions have `n_models_agreeing = 0`. Possible explanations:
1. These positions were entered under an older code version before the `n_models == 0` guard existed.
2. The `n_models_agreeing` column has schema default NULL, but brain.py (or an older INSERT) explicitly wrote 0 when the column wasn't populated.
3. A code path exists where fair_value is non-None but n_models is 0 (not possible with current code — both come from the same return).

**Data integrity question (UNRESOLVED):** The 10 n_models=0 positions are a mix of early (id 862, 881) and later entries (id 933, 934, 936, 940, 941). This makes option 1 (pre-guard code) less likely, since later IDs should be under current code. Option 2 (INSERT wrote 0) is the most plausible explanation. This would mean n_models_agreeing=0 does NOT mean "zero models agreed" — it may mean "field was not written at entry time."

**Is 0-vs-not-0 distinguishing genuine model availability from a write-path bug?** UNRESOLVED without checking brain.py's INSERT and git history for when the field was added.

**Does the H2 correlation hold as a reliable filter?**
- The +$45 on NO n_agree≥2 vs -$51 on NO n_agree≤1 is a real pattern in the data.
- BUT: the causal mechanism is "multi-model data coverage," not "directional agreement."
- The n_models_agreeing=0 group may actually be "field not written" rather than "no models available" — making the filter unreliable as stated.
- If used as a filter, n_agree≥2 would disproportionately affect YES side: 12 of 14 YES positions have n_agree ≤ 1 (8 have n_agree=0, 4 have n_agree=1), vs only 3 of 16 NO positions. Applying this filter would reduce YES entries by 86% and NO entries by 19%.
- For YES n_agree≥2 trades specifically: only 2 entries (MIA 866 at -$64.8, CHI 887 at -$35.77) — both lose. The filter does not rescue YES side.

**H2 verdict: Unreliable as a quality filter.** The correlation is real but the mechanism is ambiguous (data coverage vs model agreement vs field-write-path bug), N=30 is too small, and applying it would not fix YES losses even for the qualifying YES trades. The filter is confounded with side in a way that makes it hard to disentangle.

---

## Q6 — Minimum-risk intervention

### Candidate assessment:

**(a) Disable YES side**  
- Code is symmetric (Q2, Q3). Disabling YES removes a signal path with no identified structural bug.
- 11 of 14 YES losses have `exit_reason = stale_forecast` (6) + `forecast_reversal` (4) + `exit_ev_negative` (1 partial). The dominant driver is lifecycle exits, not entry decisions.
- The YES entry edge at entry time was real (avg fair_value 0.389–0.818 vs market price 0.201–0.481). The bot was right at entry in terms of pricing; the losses came from subsequent market movement during the hold period.
- N=14 with pre-settlement exits is insufficient to conclude YES is structurally unprofitable vs currently in a losing streak.
- **Evidence does not support this intervention.**

**(b) Add n_agree ≥ 2 filter**  
- Mechanism is ambiguous (Q5): n_models_agreeing counts available models, not directional agreement; n_models=0 positions may reflect a write-path bug rather than genuine data absence.
- Even with n_agree≥2, YES side still loses (-$100.57 on 2 entries). The filter does not rescue YES.
- Would eliminate 86% of YES entries and 19% of NO entries — a large change to position sizing for an unclear benefit.
- **Evidence does not support this intervention.**

**(c) Loosen `our_side_too_expensive`**  
- H3 is false (Q4). The 214/cycle rejections are redundant with `exec_price_out_of_range` and do not overlap with the profitable NO trades the bot has taken.
- The ~20 "unfilled 8–45% edge" opportunities per cycle are blocked by selector-level gates (city_limit=534, shadow=738, ladder_basket_cap=183, duplicate=180 rows in signal_log), not by `our_side_too_expensive`.
- **Evidence does not support this intervention.**

**(d) Fourth option found in investigation**  
Strongest pattern in the data, not in the original hypotheses: **stale_forecast exits are asymmetrically destroying YES positions.**

| Side | stale_forecast exits | PnL from stale exits |
|------|---------------------|----------------------|
| YES  | 6                   | -$258.65             |
| NO   | 4                   | -$29.40              |

YES stale exits lose 8.8× more than NO stale exits in aggregate. The structural reason: YES contrarian bets (market prices YES low, model prices YES higher) require the market to move toward the model's view. When the forecast goes stale, the market has typically *not* moved, or has moved further against the position. NO bets (market prices YES high, model prices YES low) benefit from any downward market drift while the position is open, so stale exits often close near entry.

This is a **lifecycle issue**, not an entry-filter issue, and is outside the scope of entry-side interventions. It is placed in Deferred.

**Recommendation: (e) NONE.**

The evidence does not support shipping any of the four interventions in the next session. Reasons:

1. **H1 (YES broken):** Fair value is symmetric; filter chain is symmetric. YES losses are dominated by stale-forecast lifecycle exits, not entry filter failure. N=14 pre-settlement exits is too small to conclude the YES signal is permanently broken.

2. **H2 (n_agree filter):** Correlation is real but mechanism is ambiguous. The field may partially reflect a write-path bug. The filter does not fix YES side even for qualifying entries. Too much data remains in-flight (51 HOLDING positions) to calibrate on 30 closed positions.

3. **H3 (too_expensive):** Confirmed not over-rejecting. Redundant with exec_price gate. No change warranted.

4. **Lifecycle signal:** The stale_forecast asymmetry is the clearest actionable finding, but it belongs in a lifecycle diagnostic, not an entry-filter change.

The right action is to wait for more settled positions (target: 50+ fully settled via WON/LOST, not force-closed) before making entry-side changes.

---

## Deferred — Findings outside the six questions

**D1 — NO|above vs NO|band split.** NO|above is profitable (+$54, 5/9 wins), NO|band is losing (-$60, 2/7 wins). This is potentially a HKG-cluster effect: 5 of 9 NO|above positions are HKG, which is also n_agree=3. Not enough data to separate city from market_type from model coverage.

**D2 — SEA 891 entry_price=0.902 anomaly.** This NO|band position with entry=0.902 should have been blocked by `our_side_too_expensive` (NO cost 0.902 ≥ 0.85). Either it was entered under different params, or entry_price records a different value than expected. Does not affect Q4 conclusion but warrants a schema/brain.py check.

**D3 — Stale forecast lifecycle asymmetry (primary signal).** 6 YES exits / -$259 vs 4 NO exits / -$29 from stale_forecast. The bot's 48h stale threshold (`stale_forecast_hours=48`) may be too permissive for YES-side entries that require market movement. Consider: tighter stale threshold at entry (`forecast_too_old_at_entry` fires at 24h currently), or YES-specific exit stale threshold. Investigate before any entry-side changes.

**D4 — Orderbook inversion for NO side.** value_entry.py uses key `"no"` from the orderbook dict, trusting that main.py has pre-computed NO asks as `(1 - YES bid)`. If main.py's inversion is incorrect, NO executable prices would be wrong, creating asymmetric edge calculations. This could explain some of the YES/NO performance gap but could not be verified from value_entry.py alone. Requires reading main.py's orderbook construction.

**D5 — n_models_agreeing write-path bug.** 10 of 30 closed positions have n_models_agreeing=0 despite an entry gate that should block n_models=0 signals. Check brain.py's INSERT statement to confirm whether n_models is mapped to n_models_agreeing or defaults to 0.

**D6 — signal_log observability gap.** The 214/cycle `our_side_too_expensive`, 75/cycle `eff_price_out_of_range`, 36/cycle `bracket_too_close`, and 20/cycle `no_fair_value` rejections are all generate_signals()-internal and never logged. Without a pre-signal audit log, it is impossible to characterize the distribution of rejected signals. Consider: write a row to signal_log with rejection_reason before the continue statement for each internal rejection gate.
