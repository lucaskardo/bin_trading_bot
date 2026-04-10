# FIX_PLAN.md — Weather Trading Bot
_Companion to BUGS.md. Execute in a fresh session with no running main.py loop._

## Preconditions for execution

- [ ] No paper/live loop running: `pgrep -af 'main.py'` must be empty
- [ ] Backup created: `cp data/paper_bot.db data/paper_bot.db.backup-$(date +%Y%m%d_%H%M%S)`
- [ ] Backup verified: `ls -la data/paper_bot.db.backup-*`
- [ ] Baseline test counts recorded from BUGS.md: **2281 passed / 10 failed / 2 skipped**

## Loop discipline (per task)

1. Write the test (it MUST fail before the fix)
2. Implement the fix
3. Verify: `python3 -c "import ast,os;[ast.parse(open(os.path.join(r,f)).read()) for r,_,fs in os.walk('.') for f in fs if f.endswith('.py') and '__pycache__' not in r];print('OK')"` then `python3 -m pytest tests/ -q --ignore=tests/test_ensemble_segments.py 2>&1 | tail -20`
4. If verification fails, one targeted fix + re-verify; after 3 failed attempts → write to BLOCKED.md
5. Append to FIX_LOG.md: task ID, files changed, before/after test counts, time taken

### Known flaky tests (DO NOT count as regressions)

These 10 tests fail in the full suite but pass individually. They are pre-existing test isolation bugs unrelated to the fixes in this plan. The "no regressions" gate must compare against the NAMED failing tests, not the count.

```python
KNOWN_FLAKY = {
    "tests/test_risk_guards.py::TestDailyLossHalt::test_is_risk_violation_subclass",
    "tests/test_risk_guards.py::TestDailyLossHalt::test_halt_at_exact_limit",
    "tests/test_risk_guards.py::TestDailyLossHalt::test_halt_above_limit",
    "tests/test_risk_guards.py::TestDailyLossHalt::test_no_halt_below_limit",
    "tests/test_risk_guards.py::TestDailyLossHalt::test_zero_loss_no_halt",
    "tests/test_boundary_conditions.py::TestDailyLossLimitAtStart::test_daily_loss_at_limit_raises",
    "tests/test_bug_fixes_phase1.py::TestYesSideMTM::test_check_daily_loss_limit_also_fixed",
    "tests/test_experiment_engine.py::test_signal_reconstruction_41_fields",
    "tests/test_experiment_foundation.py::test_testing_mode_guard",
    "tests/test_structural_resilience.py::TestDatabaseResilience::test_all_sqlite_connects_use_factory",
}
```

A regression is defined as: any test that PASSED at baseline but FAILS after a fix. After every task's verification, parse pytest output for failing test names; if any failing name is NOT in KNOWN_FLAKY, that is a real regression and the task must be reverted or rolled back per the loop discipline.

Note: TASK-1 will fix `test_signal_reconstruction_41_fields` (renaming it). TASK-2 will fix `test_all_sqlite_connects_use_factory`. After those tasks complete, remove their entries from KNOWN_FLAKY before continuing.

## Definition of done

All of the following must be true:

- [ ] All tasks marked complete OR moved to BLOCKED.md with justification
- [ ] Full pytest count strictly greater than baseline (new tests added for each bug)
- [ ] No regressions: every test passing at baseline still passes
- [ ] sqlite3 queries from BUGS.md Verification sections return 0 for BUG-1, BUG-3, BUG-4
- [ ] One synthetic end-to-end probe passes (see TASK-8)
- [ ] FIX_LOG.md complete and readable

---

## TASK-1 — Fix BUG-5: Signal field count test drift

**Fixes**: BUG-5  
**Files**: `tests/test_experiment_engine.py`  
**Rollback**: `git checkout tests/test_experiment_engine.py`

**Change** (3 lines):
In `test_signal_reconstruction_41_fields` (line 277), change the hardcoded assertion from:
```python
assert len(sig_dict) == 41  # verify 41 fields
```
to:
```python
assert len(sig_dict) == 42  # verify field count matches current Signal dataclass
```
Rename the test function to `test_signal_reconstruction_42_fields` to keep the name truthful.

**Test to write first**: None — the test already exists and currently fails. The test itself IS the TDD red step.

**Verification command**:
```bash
python3 -m pytest tests/test_experiment_engine.py::test_signal_reconstruction_42_fields -v
```

**Definition of done**:
`pytest tests/test_experiment_engine.py::test_signal_reconstruction_42_fields` exits 0.

---

## TASK-2 — Fix BUG-6: Exclude tmp/ from structural resilience scan

**Fixes**: BUG-6  
**Files**: `tests/test_structural_resilience.py`  
**Rollback**: `git checkout tests/test_structural_resilience.py`

**Change** (1 line):
In `test_all_sqlite_connects_use_factory`, find the `excluded_dirs` set and add `"tmp"`:
```python
excluded_dirs = {"tests", "scripts", "__pycache__", "tmp"}
```

**Test to write first**: None — the test already exists and currently fails.

**Verification command**:
```bash
python3 -m pytest tests/test_structural_resilience.py::TestDatabaseResilience::test_all_sqlite_connects_use_factory -v
```

**Definition of done**:
`pytest tests/test_structural_resilience.py::TestDatabaseResilience::test_all_sqlite_connects_use_factory` exits 0.

---

## TASK-4 — Fix BUG-1: Make sidecar lineage atomic with SAVEPOINT

**Fixes**: BUG-1  
**Files**: `strategy_router/brain.py`  
**Rollback**: `git checkout strategy_router/brain.py`

**Test to write first** (must fail before fix):

Add to `tests/test_sidecar_lineage.py` (create if absent):
```python
"""Tests that brain.py atomically commits sidecar opportunity_audit + signal_log."""
import pytest
from unittest.mock import patch

def test_brain_rolls_back_audit_when_signal_log_fails(tmp_path, monkeypatch):
    """If Brain._write_signal_log raises during the sidecar block,
    opportunity_audit rows for that cycle must NOT be committed."""
    from tests.helpers.factories import make_db
    # Reuse the harness from test_opportunity_brain_integration.py
    from tests.test_opportunity_brain_integration import _make_brain, _GoodSidecar

    conn = make_db(tmp_path)
    # Make sure the sidecar can reach the policy-accepted path
    conn.execute(
        "INSERT OR REPLACE INTO sidecar_stages (name, stage, updated_at) VALUES (?,?,?)",
        ("good_sidecar", "PAPER_SMALL", "2026-04-09T00:00:00+00:00"),
    )
    conn.commit()

    brain = _make_brain(conn)
    brain._cycle_number = 88888
    brain._sidecars = [_GoodSidecar()]

    # Force _write_signal_log to raise
    def _explode(*args, **kwargs):
        raise RuntimeError("simulated signal_log failure")
    monkeypatch.setattr(brain, "_write_signal_log", _explode)

    # Run cycle — strict mode OFF, so the failure should be caught at brain.py:1134
    brain.run_cycle(markets=[], forecasts=[], open_positions=[])

    # Assert: zero audit rows for cycle 88888 (savepoint rollback worked)
    count = conn.execute(
        "SELECT COUNT(*) FROM opportunity_audit WHERE cycle_number=88888"
    ).fetchone()[0]
    assert count == 0, (
        f"Expected 0 audit rows after _write_signal_log failure, got {count}. "
        "Sidecar SAVEPOINT rollback is broken."
    )
```

If `_GoodSidecar` is not exported from `test_opportunity_brain_integration.py`, copy its definition into the new test file. The point is to invoke the real `brain.run_cycle` path so any future regression that removes the SAVEPOINT will fail this test.

**Change** (brain.py, ~lines 1055–1117):

Wrap the opportunity_audit inserts and `_write_signal_log` in a named SAVEPOINT:

1. Before the opportunity_audit insert loop (before line 1055), add:
   ```python
   _sp_name = f"sidecar_audit_{self._cycle_number}"
   self.conn.execute(f"SAVEPOINT {_sp_name}")
   ```

2. Change the `_write_signal_log` exception handler (lines 1111–1113) from:
   ```python
   except Exception as _siglog_exc:
       _log(f"[brain] sidecar signal_log write failed (non-critical): {_siglog_exc}")
   ```
   to:
   ```python
   except Exception as _siglog_exc:
       _log(f"[brain] sidecar signal_log write failed — rolling back audit rows: {_siglog_exc}")
       try:
           self.conn.execute(f"ROLLBACK TO SAVEPOINT {_sp_name}")
           self.conn.execute(f"RELEASE SAVEPOINT {_sp_name}")
       except Exception as _rb_exc:
           _log(f"[brain] savepoint rollback failed: {_rb_exc}")
       raise  # propagate to outer handler (brain.py:1134) which logs and continues
   ```

3. After the commit at line 1115 (success path), add:
   ```python
   self.conn.execute(f"RELEASE SAVEPOINT {_sp_name}")
   ```

**Key constraint**: Do NOT place the SAVEPOINT before the core signal_log commit at line 855 — that commit boundary must remain unchanged. Only the sidecar block (lines ~1050–1117) is wrapped.

**Verification**:
```bash
python3 -m pytest tests/test_sidecar_lineage.py -v
```
And DB invariant (post-fix, for new cycles):
```bash
sqlite3 data/paper_bot.db "
SELECT COUNT(*) FROM opportunity_audit oa
WHERE oa.policy_decision IN ('PAPER_SMALL','PAPER_NORMAL')
  AND oa.cycle_number > 101411  -- only new cycles, not legacy orphans
  AND NOT EXISTS (
    SELECT 1 FROM signal_log sl
    WHERE sl.cycle_number = oa.cycle_number AND sl.strategy_name = oa.source
  );
"
# Must return 0 after running a paper cycle
```

**Definition of done**:
- `pytest tests/test_sidecar_lineage.py` passes
- Zero new orphaned audit rows after running one paper cycle (`python3 main.py --paper`)

---

## TASK-5 — Fix BUG-4: Scope sidecar Kelly wins/losses to strategy_name

**Fixes**: BUG-4  
**Files**: `strategy_router/brain.py`  
**Rollback**: `git checkout strategy_router/brain.py`

**Test to write first** (must fail before fix):

Add to `tests/test_sidecar_kelly.py` (create if absent):
```python
"""Tests that sidecar Kelly sizing uses strategy-specific win/loss history."""
import sqlite3
from tests.helpers.factories import make_db, make_position

def test_kelly_query_scoped_to_strategy(tmp_path):
    """_wins/_losses for sidecar Kelly must exclude other strategies at same city."""
    conn = make_db(tmp_path)
    # Insert value_entry won positions at NYC
    for _ in range(20):
        make_position(conn, strategy_name="value_entry", city="NYC",
                      status="WON", source_env="paper")
    # Insert revision_momentum lost position at NYC
    make_position(conn, strategy_name="revision_momentum", city="NYC",
                  status="LOST", source_env="paper")
    conn.commit()
    
    # The per-strategy query should return (0, 1) for revision_momentum at NYC
    row = conn.execute(
        "SELECT SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN status='LOST' THEN 1 ELSE 0 END) "
        "FROM positions WHERE city=? AND strategy_name=? AND status IN ('WON','LOST') "
        "AND (source_env IN ('paper','live') OR source_env IS NULL)",
        ("NYC", "revision_momentum"),
    ).fetchone()
    assert row[0] == 0   # zero wins for revision_momentum
    assert row[1] == 1   # one loss for revision_momentum

    # Confirm the BUG: current city-only query would return (20, 1)
    city_only = conn.execute(
        "SELECT SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN status='LOST' THEN 1 ELSE 0 END) "
        "FROM positions WHERE city=? AND status IN ('WON','LOST') "
        "AND (source_env IN ('paper','live') OR source_env IS NULL)",
        ("NYC",),
    ).fetchone()
    assert city_only[0] == 20  # inflated by value_entry wins — the bug
```

**Change** (brain.py, ~lines 1027–1035):

Change the `_wr_row` query from:
```python
_wr_row = self.conn.execute(
    "SELECT SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END), "
    "SUM(CASE WHEN status='LOST' THEN 1 ELSE 0 END) "
    "FROM positions WHERE city=? AND status IN ('WON','LOST') "
    "AND (source_env IN ('paper', 'live') OR source_env IS NULL)",
    (_opp.city,),
).fetchone()
```
to:
```python
_wr_row = self.conn.execute(
    "SELECT SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END), "
    "SUM(CASE WHEN status='LOST' THEN 1 ELSE 0 END) "
    "FROM positions WHERE city=? AND strategy_name=? AND status IN ('WON','LOST') "
    "AND (source_env IN ('paper', 'live') OR source_env IS NULL)",
    (_opp.city, _opp.source),
).fetchone()
```

No other changes needed. The `_conservative_kelly()` fallback (Beta(1,1) prior when wins+losses < 2) already handles the no-history case conservatively.

**Verification**:
```bash
python3 -m pytest tests/test_sidecar_kelly.py -v
```

**Definition of done**:
`pytest tests/test_sidecar_kelly.py::test_kelly_query_scoped_to_strategy` passes.

---

## TASK-6 — Fix BUG-2: Add per-sidecar legacy fence to PromotionLadder queries

**Fixes**: BUG-2  
**Files**: `state/db.py` (schema migration), `opportunity/promotion.py`, `strategy_router/brain.py` (populate quarantine_start_at)  
**Rollback**: Schema migration is irreversible via `ALTER TABLE`; restore from DB backup if needed. `git checkout state/db.py opportunity/promotion.py strategy_router/brain.py` for code rollback.

**Steps in order**: (a) schema migration, (b) backfill existing sidecars, (c) PromotionLadder reads fence, (d) brain.py writes fence on quarantine activation.

### Step 6a — Schema migration

**Test to write first** (must fail before fix):
```python
# tests/test_promotion_fence.py
def test_sidecar_stages_has_quarantine_start_at_column(tmp_path):
    from tests.helpers.factories import make_db
    conn = make_db(tmp_path)
    cols = [row[1] for row in conn.execute("PRAGMA table_info(sidecar_stages)")]
    assert "quarantine_start_at" in cols
```

**Change** (`state/db.py` — inside `_migrate_schema`): add a call to `_add_column_if_missing`:
```python
_add_column_if_missing(conn, "sidecar_stages", "quarantine_start_at", "TEXT")
```
Place it after the existing sidecar_stages column additions (following project convention in `_migrate_schema`).

### Step 6b — Backfill existing sidecars

After the migration runs, populate `quarantine_start_at` for the two known quarantined sidecars via a one-time SQL command (can be run from the Python REPL or added to a migration script):
```sql
UPDATE sidecar_stages
SET quarantine_start_at = '2026-04-09T00:00:00+00:00'
WHERE name IN ('revision_momentum', 'ladder_rv')
  AND quarantine_start_at IS NULL;
```

_Note: Fence is set to the day after commit 9e40727 (2026-04-08 15:31 UTC) to provide a safe margin for any cycles that ran on the old code immediately after the commit but before the loop was restarted._

### Step 6c — PromotionLadder reads the fence

**Test to write first** (must fail before fix, requires Step 6a to pass):

Add to `tests/test_promotion_fence.py`:
```python
from tests.helpers.factories import make_db, make_position
from opportunity.promotion import PromotionLadder
from opportunity.types import StrategyStage

def test_promotion_excludes_pre_fence_positions(tmp_path):
    """Sidecar with 30+ pre-fence wins and a quarantine_start_at must NOT promote."""
    conn = make_db(tmp_path)
    pre_fence = "2026-04-08T12:00:00+00:00"
    fence = "2026-04-09T00:00:00+00:00"
    for _ in range(35):
        make_position(conn, strategy_name="test_sidecar", city="NYC",
                      status="WON", source_env="paper",
                      opened_at=pre_fence, closed_at=pre_fence, realized_pnl=1.0)
    conn.execute(
        "INSERT OR IGNORE INTO sidecar_stages "
        "(name, stage, quarantine_start_at, updated_at) VALUES (?,?,?,?)",
        ("test_sidecar", "PAPER_SMALL", fence, fence),
    )
    conn.commit()

    PromotionLadder().evaluate(conn)  # no constructor args; reads fence from DB

    row = conn.execute("SELECT stage FROM sidecar_stages WHERE name='test_sidecar'").fetchone()
    assert row[0] == StrategyStage.PAPER_SMALL.value  # pre-fence wins don't count

def test_promotion_includes_post_fence_positions(tmp_path):
    """Sidecar with 30+ post-fence wins should promote from PAPER_SMALL to PAPER_NORMAL."""
    conn = make_db(tmp_path)
    fence = "2026-04-09T00:00:00+00:00"
    post_fence = "2026-04-10T00:00:00+00:00"
    for _ in range(35):
        make_position(conn, strategy_name="test_sidecar", city="NYC",
                      status="WON", source_env="paper",
                      opened_at=post_fence, closed_at=post_fence, realized_pnl=1.0)
    conn.execute(
        "INSERT OR IGNORE INTO sidecar_stages "
        "(name, stage, quarantine_start_at, updated_at) VALUES (?,?,?,?)",
        ("test_sidecar", "PAPER_SMALL", fence, post_fence),
    )
    conn.commit()

    PromotionLadder().evaluate(conn)

    row = conn.execute("SELECT stage FROM sidecar_stages WHERE name='test_sidecar'").fetchone()
    assert row[0] == StrategyStage.PAPER_NORMAL.value  # post-fence wins count
```

**Change** (`opportunity/promotion.py`):

In `_evaluate_sidecar`, read `quarantine_start_at` from the stage row (add it to the SELECT):
```python
stage_row = conn.execute(
    "SELECT stage, crash_count, crash_free_cycles, quarantine_start_at "
    "FROM sidecar_stages WHERE name=?",
    (name,),
).fetchone()
...
_fence = stage_row[3]  # quarantine_start_at; may be None
```

Pass `_fence` to the three private methods. Add `opened_at_floor: str | None = None` to `_rolling_pnl` and `_trade_pnl`; add `timestamp_floor: str | None = None` to `_counterfactual_pnl`:

- `_rolling_pnl`: add `AND (:floor IS NULL OR opened_at >= :floor)` to the WHERE clause (use named params to avoid positional confusion)
- `_trade_pnl`: same
- `_counterfactual_pnl`: add `AND (:floor IS NULL OR timestamp >= :floor)` against `opportunity_audit.timestamp`

### Step 6d — brain.py writes fence on quarantine activation

When the quarantine override is set AND a sidecar moves from any stage to the quarantine state, set `quarantine_start_at`. In practice this was set manually (04-07); ensure `_evaluate_sidecar` writes it once if NULL:
```python
# In _evaluate_sidecar, after INSERT OR IGNORE:
conn.execute(
    "UPDATE sidecar_stages SET quarantine_start_at=? WHERE name=? AND quarantine_start_at IS NULL",
    (now, name),
)
```
This auto-sets the fence to the first time the sidecar is seen, providing a safe default for future sidecars.

**Verification**:
```bash
python3 -m pytest tests/test_promotion_fence.py -v
```

**DB verification** (after backfill):
```bash
sqlite3 data/paper_bot.db "SELECT name, quarantine_start_at FROM sidecar_stages;"
# Both revision_momentum and ladder_rv should show 2026-04-09T00:00:00+00:00
```

**Definition of done**:
- `pytest tests/test_promotion_fence.py` passes (both tests)
- `SELECT quarantine_start_at FROM sidecar_stages WHERE name='revision_momentum'` returns a non-NULL value

---

## TASK-7 — Fix BUG-3: Migrate historical zero-size PAPER_SMALL rows

_Note: This task runs after TASK-6 so the fence can be validated against real contaminated data before the data is rewritten._

**Fixes**: BUG-3  
**Files**: DB data migration only (no code change needed — guard already exists)  
**Rollback**: `cp data/paper_bot.db.backup-<timestamp> data/paper_bot.db` (restore from precondition backup)

**Change**: Run this SQL migration and verify result:
```bash
sqlite3 data/paper_bot.db "
BEGIN;
UPDATE opportunity_audit
SET policy_decision = 'REJECT_ZERO_SIZE'
WHERE policy_decision IN ('PAPER_SMALL', 'PAPER_NORMAL')
  AND (approved_size_usd IS NULL OR approved_size_usd <= 0);
COMMIT;
"
```

**Test to write first**: Add to `tests/test_opportunity_audit_migration.py` (create if absent):
```python
def test_zero_size_paper_decisions_migrated_to_reject(tmp_path):
    """Migration SQL must reclassify zero-size PAPER decisions to REJECT_ZERO_SIZE."""
    from tests.helpers.factories import make_db
    conn = make_db(tmp_path)
    # Insert a synthetic zero-size PAPER_SMALL row
    conn.execute(
        "INSERT INTO opportunity_audit "
        "(cycle_number, timestamp, source, market_id, city, side, "
        " predicted_edge, confidence, epistemic_uncertainty, "
        " policy_decision, tier, approved_size_usd) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (1, "2026-01-01T00:00:00+00:00", "test_sidecar",
         "MKT-001", "NYC", "YES", 0.05, 0.8, 0.02,
         "PAPER_SMALL", 1, 0.0),
    )
    conn.commit()

    # Run the same migration SQL the task uses
    conn.execute(
        "UPDATE opportunity_audit "
        "SET policy_decision = 'REJECT_ZERO_SIZE' "
        "WHERE policy_decision IN ('PAPER_SMALL','PAPER_NORMAL') "
        "AND (approved_size_usd IS NULL OR approved_size_usd <= 0)"
    )
    conn.commit()

    row = conn.execute(
        "SELECT policy_decision FROM opportunity_audit WHERE source='test_sidecar'"
    ).fetchone()
    assert row[0] == "REJECT_ZERO_SIZE"
```

The live-DB count assertion stays in the Definition of Done, not in the test.

**Verification**:
```bash
sqlite3 data/paper_bot.db "SELECT COUNT(*) FROM opportunity_audit WHERE policy_decision IN ('PAPER_SMALL','PAPER_NORMAL') AND (approved_size_usd IS NULL OR approved_size_usd <= 0);"
# Must return 0
```

**Definition of done**:
The above sqlite3 query returns `0`.

---

## TASK-8 — End-to-end sidecar lineage probe

**Fixes**: supports BUG-1, BUG-4 (integration verification)  
**Files**: `tests/test_sidecar_e2e_probe.py` (new test file)  
**Rollback**: N/A (test-only)

After TASK-4 and TASK-5 are complete, run one paper cycle and verify:

```bash
python3 main.py --paper
sqlite3 data/paper_bot.db "
-- Probe 0: positive control — confirm the cycle actually wrote opportunities
SELECT 'has_opportunities' as check_name, COUNT(*) as count FROM opportunity_audit
WHERE cycle_number = (SELECT MAX(cycle_number) FROM opportunity_audit)
-- Must be > 0. If 0, the probe is vacuous — re-run main.py --paper up to 3 times.
UNION ALL
-- Probe 1: no new orphaned audit rows
SELECT 'orphaned_audit' as check_name, COUNT(*) as count FROM opportunity_audit oa
WHERE oa.cycle_number = (SELECT MAX(cycle_number) FROM opportunity_audit)
  AND oa.policy_decision IN ('PAPER_SMALL','PAPER_NORMAL')
  AND NOT EXISTS (
    SELECT 1 FROM signal_log sl
    WHERE sl.cycle_number = oa.cycle_number AND sl.strategy_name = oa.source
  )
UNION ALL
-- Probe 2: no new zero-size PAPER decisions
SELECT 'zero_size_paper', COUNT(*) FROM opportunity_audit
WHERE cycle_number = (SELECT MAX(cycle_number) FROM opportunity_audit)
  AND policy_decision IN ('PAPER_SMALL','PAPER_NORMAL')
  AND (approved_size_usd IS NULL OR approved_size_usd <= 0)
UNION ALL
-- Probe 3: sidecar_stages not promoting past SHADOW without override
SELECT 'unexpected_promotion', COUNT(*) FROM sidecar_stages
  WHERE stage IN ('PAPER_NORMAL','TRUSTED')
  AND name IN ('revision_momentum','ladder_rv');
"
# Probe 0 must be > 0. Probes 1-3 must all be 0.
# If Probe 0 returns 0 after 3 retries, write to BLOCKED.md:
# "E2E probe could not produce any sidecar opportunities — manual investigation required."
```

**Definition of done**: Probe 0 returns > 0 AND Probes 1–3 all return 0.

---

## Open Concerns

1. **Signal_log mystery**: Open Concern #1 (signal_log mystery for revision_momentum/ladder_rv) will be resolved as a side effect of TASK-4. After TASK-4 lands and the loop runs one paper cycle, query: `SELECT COUNT(*) FROM signal_log WHERE strategy_name='revision_momentum' AND cycle_number > <last_pre_fix_cycle>`. If > 0, the swallow was the cause. If 0, escalate: a selector gate is rejecting all sidecar signals before `_write_signal_log` is called, requiring follow-up investigation.

2. **Test isolation (DailyLossHalt)**: 7 tests fail in the full suite but pass individually. Root cause appears to be shared mock state or `_TESTING_MODE` flag leakage between tests. This was not investigated in depth. If these tests cause CI failures, investigate `conftest.py` for missing teardown of `_TESTING_MODE` or mock patches.
