# BUGS.md — Weather Trading Bot Audit
_Generated: 2026-04-08 (read-only audit session, no code modified)_

## Baseline

- **Test counts**: 2281 passed, 10 failed, 2 skipped (full suite, ignoring test_ensemble_segments.py)
- **DB snapshot**: paper_bot.db, ~30MB, cycles 101329–101411 in opp_audit/signal_log

### Pre-existing failing tests (not introduced by this audit)

| Test | Failure mode |
|------|-------------|
| test_risk_guards.py::TestDailyLossHalt (5 tests) | Pass in isolation; fail in full suite — test isolation/state leakage |
| test_boundary_conditions.py::TestDailyLossLimitAtStart::test_daily_loss_at_limit_raises | Same isolation issue |
| test_bug_fixes_phase1.py::TestYesSideMTM::test_check_daily_loss_limit_also_fixed | Same isolation issue |
| test_experiment_engine.py::test_signal_reconstruction_41_fields | Signal dataclass grew to 42 fields; test asserts 41 |
| test_experiment_foundation.py::test_testing_mode_guard | Isolation issue |
| test_structural_resilience.py::test_all_sqlite_connects_use_factory | `tmp/root_audit/root_cause_audit.py` not excluded from scan |

---

## BUG-1: Sidecar lineage non-atomic — signal_log exception swallowed before commit

**Tier**: truth  
**Severity**: critical  
**Evidence**:
- `strategy_router/brain.py:1111–1115`:
  ```python
  try:
      self._write_signal_log(self.conn, self._cycle_number, _sidecar_orders)
  except Exception as _siglog_exc:
      _log(f"[brain] sidecar signal_log write failed (non-critical): {_siglog_exc}")
  # ↑ exception swallowed; execution falls through to:
  self.conn.commit()   # line 1115 — commits opportunity_audit rows regardless
  ```
- `opportunity_audit` inserts (brain.py:1055–1070) precede `_write_signal_log` in the same transaction and have per-row exception swallowing.
- **DB corroboration**: `signal_log` has 0 rows for `revision_momentum` and `ladder_rv`, despite `opportunity_audit` holding 1384 rows for those sidecars across 83 cycles. During the 04-06/04-07 PAPER_SMALL window, ~360 non-zero-size opportunities were converted to signals and should have written to `signal_log`. The empty result strongly suggests `_write_signal_log` was failing silently and the exception was swallowed.

**Root cause**: The inner `except` at brain.py:1112 catches and logs the `_write_signal_log` failure but does not re-raise or roll back, so the outer `commit()` at line 1115 unconditionally commits whatever `opportunity_audit` rows are pending. There is no savepoint to roll them back.

**Symptom**: `opportunity_audit` rows exist without any matching `signal_log` rows. Any join on `signal_uid` or cycle attribution across the two tables returns nulls. PnL attribution by sidecar signal is impossible. Observer/reporting queries see ghost opportunities that were never actually signaled.

**Fix sketch**: Wrap the `opportunity_audit` inserts and `_write_signal_log` in a single named SQLite SAVEPOINT. If `_write_signal_log` raises, `ROLLBACK TO SAVEPOINT` and re-raise into the outer handler (which already exists at brain.py:1134). This makes the pair atomically consistent: either both commit or neither does.

**Verification**:
```sql
-- After fix: for any cycle, every opportunity_audit row with a non-SHADOW_ONLY/REJECT decision
-- must have a matching signal_log row:
SELECT COUNT(*) FROM opportunity_audit oa
WHERE oa.policy_decision IN ('PAPER_SMALL','PAPER_NORMAL')
  AND NOT EXISTS (
    SELECT 1 FROM signal_log sl
    WHERE sl.cycle_number = oa.cycle_number AND sl.strategy_name = oa.source
  );
-- Must return 0 for all NEW cycles (legacy orphans are a separate issue)
```
Test: inject a mock that makes `conn.executemany()` raise inside `_write_signal_log`; assert that `opportunity_audit` has 0 rows for that cycle after commit.

**Risk**: If re-raising propagates to the outer handler and `OPPORTUNITY_LAYER_STRICT=0` (default), the opportunity layer logs a failure but the cycle continues — net effect is one cycle with no sidecar audit rows (same as current behavior on failure). No regression for normal cycles.

---

## BUG-2: PromotionLadder legacy fence absent — contaminated metrics can promote sidecars

**Tier**: truth  
**Severity**: medium  
**Evidence**:
- `opportunity/promotion.py:160–169` (`_rolling_pnl`): filters positions by `source_env IN ('paper','live') OR source_env IS NULL` but **no** cycle_number or `opened_at` timestamp fence. All paper positions, including pre-quarantine ones, are included.
- `opportunity/promotion.py:188–199` (`_trade_pnl`): same filter, same gap.
- `opportunity/promotion.py:173–184` (`_counterfactual_pnl`): queries `opportunity_audit` with only `WHERE source=? AND policy_decision='SHADOW_ONLY'`. `opportunity_audit` has **no `source_env` column**, so even the environment filter cannot be applied. All 625 SHADOW_ONLY rows for `revision_momentum` are summed regardless of which regime they came from.
- `sidecar_stages` DB: `revision_momentum` last promoted 2026-04-06, demoted 2026-04-07; `ladder_rv` demoted 2026-04-06. Both currently SHADOW.

**Root cause**: The promotion queries treat `source_env='paper'` as a sufficient purity filter, but `source_env='paper'` covers both pre-quarantine contaminated rows and post-quarantine clean rows. There is no `opened_at` or `cycle_number` floor to isolate data from the post-quarantine regime. `opportunity_audit` has no `source_env` column at all.

**Symptom**: `PromotionLadder.evaluate()` can promote a sidecar from SHADOW → PAPER_SMALL based on counterfactual PnL that includes pre-quarantine noisy shadow signals. If `_rolling_pnl` returns None (fewer than 20 closed positions, possible for `ladder_rv` with 22 total positions), the demotion check is skipped and only the contaminated counterfactual check gates promotion. The `sidecar_stages` table can then show PAPER_SMALL, misleading operators who use `SIDECAR_STAGE_OVERRIDE` for controlled validation.

**Mitigation in place**: Brain.py:1017–1024 hardcodes SHADOW for both sidecars unless `SIDECAR_STAGE_OVERRIDE` env var is set — so live trading is not affected today.

**Fix sketch**:
1. Add an `opened_at_floor` parameter (default: quarantine timestamp `2026-04-07T00:00:00+00:00`) to `_rolling_pnl` and `_trade_pnl` and add `AND opened_at >= ?` to their queries.
2. Add a `cycle_number_floor` parameter to `_counterfactual_pnl` and add `AND cycle_number >= ?` to the `opportunity_audit` query (the table does have `cycle_number`).
3. Wire these floors through `_evaluate_sidecar` → read `min_cycle_number` and `min_opened_at` from a config or from the sidecar's `updated_at` timestamp in `sidecar_stages`.

**Verification**:
```sql
-- After fix: PromotionLadder should never promote a sidecar whose positions
-- are all from before the quarantine date. Testable by inserting synthetic
-- pre-quarantine positions and verifying promote() does not fire.
SELECT stage FROM sidecar_stages WHERE name='revision_momentum';
-- Must remain 'SHADOW' when all positions predate 2026-04-07 fence.
```

**Risk**: Tightening the fence reduces the data window available for promotion decisions. With only a few weeks of post-quarantine data, sidecars may never meet the 30-trade threshold for PAPER_NORMAL — this is acceptable; premature promotion is more dangerous than delayed promotion.

---

## BUG-3: Historical zero-size PAPER_SMALL rows in opportunity_audit

**Tier**: truth  
**Severity**: low  
**Evidence**:
```sql
SELECT policy_decision, COUNT(*), SUM(CASE WHEN approved_size_usd<=0 THEN 1 ELSE 0 END)
FROM opportunity_audit GROUP BY policy_decision;
-- revision_momentum|PAPER_SMALL|519|159
-- ladder_rv|PAPER_SMALL|110|22
-- revision_momentum|REJECT_ZERO_SIZE|1|1  ← guard works for new rows
```
181 rows exist in `opportunity_audit` with `policy_decision='PAPER_SMALL'` and `approved_size_usd=0`. The current guard at `strategy_router/brain.py:1044–1049` converts these to `REJECT_ZERO_SIZE` before insert, so no new rows can be created. These are legacy rows written before the guard existed.

**Root cause**: The REJECT_ZERO_SIZE guard was added to `brain.py` after the first PAPER_SMALL promotion window (04-06/04-07). The 181 rows reflect a period when `_conservative_kelly()` returned 0 (thin city win/loss history → Beta 10th-percentile near 0 → Kelly ≤ 0 → size=0) but the guard did not yet exist.

**Symptom**: Any aggregate over `policy_decision='PAPER_SMALL'` that assumes non-zero size (e.g., acceptance rate, average approved size) will be wrong. Reporting queries treating all PAPER_SMALL rows as actually-sized trades are misleading.

**Fix sketch**: One-time SQL data migration:
```sql
UPDATE opportunity_audit
SET policy_decision = 'REJECT_ZERO_SIZE'
WHERE policy_decision = 'PAPER_SMALL' AND approved_size_usd <= 0;
```
No code changes needed; guard already prevents new occurrences.

**Verification**:
```sql
SELECT COUNT(*) FROM opportunity_audit
WHERE policy_decision IN ('PAPER_SMALL','PAPER_NORMAL') AND approved_size_usd <= 0;
-- Must return 0
```

**Risk**: Reclassifying historical rows changes reporting counts. If any downstream query counts `PAPER_SMALL` rows specifically, it will see a lower number. The semantic meaning (zero-size = not actually a trade) is more accurate after migration.

---

## BUG-4: Sidecar Kelly sizing uses city-global wins/losses, not per-strategy

**Tier**: money  
**Severity**: high  
**Evidence**:
- `strategy_router/brain.py:1027–1035`:
  ```python
  _wr_row = self.conn.execute(
      "SELECT SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END), "
      "SUM(CASE WHEN status='LOST' THEN 1 ELSE 0 END) "
      "FROM positions WHERE city=? AND status IN ('WON','LOST') "
      "AND (source_env IN ('paper', 'live') OR source_env IS NULL)",
      (_opp.city,),
  ).fetchone()
  ```
  Filter: `city=?` only. No `strategy_name` filter.
- `_wins` and `_losses` are then passed to `apply_policy(..., wins=_wins, losses=_losses, ...)` (brain.py:1040).
- `apply_policy` feeds these into `_conservative_kelly()` which uses `Beta(wins+1, losses+1).ppf(0.10)` to compute the Kelly fraction (policy.py:50–52).

**Root cause**: The query counts WON/LOST positions across all strategies at that city. With `value_entry` having many WON positions in e.g. NYC, `_wins` for a NYC revision_momentum opportunity will be inflated by every value_entry win at NYC. The Beta posterior's 10th-percentile shifts upward with more wins, producing a larger Kelly fraction for the sidecar than its own actual track record justifies.

**Symptom**: Sidecars receive Kelly-based sizes that are inflated by the core strategy's win rate. A sidecar with no win history at NYC gets the same (or larger) Kelly as if it had the same track record as `value_entry`. This masks true sidecar risk and leads to oversizing during PAPER_SMALL stage.

**Fix sketch**: Add `AND strategy_name=?` to the `WHERE` clause and pass `_opp.source` as the second bind parameter. The query becomes:
```sql
WHERE city=? AND strategy_name=? AND status IN ('WON','LOST')
AND (source_env IN ('paper','live') OR source_env IS NULL)
```
When no sidecar-specific history exists, the Beta(1,1) uniform prior already provides the fallback (p=0.10) which is conservative. No additional default handling needed.

**Verification**:
```sql
-- After fix: for a city where value_entry has 50 WON but revision_momentum has 0,
-- the _wins/_losses query for revision_momentum at that city must return (0, 0).
SELECT SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END),
       SUM(CASE WHEN status='LOST' THEN 1 ELSE 0 END)
FROM positions WHERE city='NYC' AND strategy_name='revision_momentum'
  AND status IN ('WON','LOST')
  AND (source_env IN ('paper','live') OR source_env IS NULL);
-- Must return 0|0 (no sidecar history at NYC)
```
Test: insert synthetic positions for value_entry and revision_momentum at the same city; assert the Kelly query for revision_momentum returns only revision_momentum wins.

**Risk**: The fix will reduce sidecar Kelly sizes for cities with existing core strategy win history, making sidecar positions smaller. This is the correct conservative behavior and aligns with the intent of using Beta-posterior Kelly.

---

## BUG-5: Signal dataclass field count test drift (42 vs 41)

**Tier**: test infrastructure  
**Severity**: low  
**Evidence**: `tests/test_experiment_engine.py:277` asserts `len(asdict(sig)) == 41` but Signal now has 42 fields.  
**Root cause**: A field was added to `strategies/base.py::Signal` without updating this test.  
**Fix sketch**: Update the assertion to `== 42` (or make it dynamic: `assert len(sig_dict) > 0` and add a separate test for the new field).  
**Verification**: `pytest tests/test_experiment_engine.py::test_signal_reconstruction_41_fields` passes.

---

## BUG-6: tmp/ directory not excluded from structural resilience scan

**Tier**: test infrastructure  
**Severity**: low  
**Evidence**: `tests/test_structural_resilience.py:302` fails because `tmp/root_audit/root_cause_audit.py:17` contains `sqlite3.connect()`. The excluded_dirs set contains `{"tests", "scripts", "__pycache__"}` but not `"tmp"`.  
**Root cause**: `tmp/` is not in `excluded_dirs` in the structural resilience test.  
**Fix sketch**: Add `"tmp"` to the `excluded_dirs` set in `test_all_sqlite_connects_use_factory`.  
**Verification**: `pytest tests/test_structural_resilience.py::TestDatabaseResilience::test_all_sqlite_connects_use_factory` passes.

---

## Summary

| Bug | Tier | Severity | Files |
|-----|------|----------|-------|
| BUG-1: Lineage non-atomic | truth | **critical** | strategy_router/brain.py:1111–1115 |
| BUG-2: PromotionLadder legacy fence | truth | medium | opportunity/promotion.py:160–200 |
| BUG-3: Historical zero-size PAPER_SMALL rows | truth | low | opportunity_audit DB (data migration) |
| BUG-4: Per-city Kelly inflated for sidecars | money | **high** | strategy_router/brain.py:1027–1035 |
| BUG-5: Signal field count test drift | test | low | tests/test_experiment_engine.py:277 |
| BUG-6: tmp/ not excluded from factory scan | test | low | tests/test_structural_resilience.py |

**Not bugs** (investigated and cleared):
- B1/zero-size guard: guard at brain.py:1044–1049 is present; REJECT_ZERO_SIZE prevents new contamination
- B2/cycle_number alignment: explicit alignment at main.py:1161; all writes use same cycle_number
- C1/selector budget: remaining_budget enforced correctly at selector.py:317 and :246
- C2/entry-exit MC asymmetry: exit uses `use_mc=False` intentionally (comment in lifecycle.py: "analytic, no MC noise"); `compute_fair_value` auto-loads `bias_table` from `conn` when not explicitly passed (forecaster.py:300–304)
- C3/exit cost realism: formula correct — exit fees embedded in `get_exit_price()`, entry fees subtracted separately; no double-counting
- C4/calibrator band/below: `market_type` and `low_f` correctly passed to `compute_fair_value`; outcome logic handles all three types (calibrator.py:361–368)
