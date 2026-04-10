# Weather Trading Bot — Agent Directives

## Commands
```bash
python3 main.py --paper           # single paper cycle
python3 main.py --paper --loop    # continuous (reads POLL_INTERVAL_S from .env)
python3 main.py --live --loop     # live trading
python3 main.py --status          # portfolio view
```

## Honest MTM single source of truth
All open-position PnL and equity-decomposition calculations MUST go through
dashboard/mtm_helpers.py. Inline `current_price - entry_price` arithmetic
in any dashboard endpoint or UI component is a bug. Use raw_mark_pnl() for
the optimistic mark display and net_liquidation_pnl() for the honest value.
See Phase 3 of PLAN_v3.md for the rationale. Enforced by tests/test_truth_layer.py.

## Architecture (rules Claude can't infer from code)
- ONE canonical fair-value function: compute_fair_value() in core/forecaster.py. All callers use it.
- Ensemble endpoint: ensemble-api.open-meteo.com (different from forecast endpoint).
- Portfolio table: always WHERE id=1 (singleton). Never insert, only update.
- cash_available = bankroll (bankroll already tracks deductions).
- CITY_COORDS uses AIRPORT coordinates (where Polymarket settles), NOT city centers.
- Position status in DB is 'OPENED' (not 'OPEN'). All queries must use 'OPENED'.
- PAPER_PARAMS_OVERRIDES applied via dataclasses.replace() — never mutate PARAMS singleton.
- Paper DB: data/paper_bot.db (separate from data/bot.db).

## Verification
After completing a task phase, run:
```bash
python3 -m pytest tests/ -q --ignore=tests/test_ensemble_segments.py
```
Fix ALL errors. FORBIDDEN from reporting success if tests fail.
If no tests cover your change, write one before claiming done.
PostToolUse hook auto-checks syntax after every .py write.

## Edit Safety
- Before EVERY file edit, re-read the file. Do not trust cached context.
- After editing, read the file again to confirm the change applied.
- The Edit tool fails silently when old_string doesn't match stale context.
- Never batch more than 3 edits to the same file without a verification read.

## Context Management
- After 10+ messages, re-read any file before editing it.
- Keep each task phase under 5 files.
- Use subagents for tasks touching 5+ independent files.
- When compacting, preserve: modified file paths, test commands, current step number, bug patterns.

## Search Safety
- grep is text matching, not semantic search. If results look small, re-run narrower.
- Tool results over 50,000 chars are silently truncated.
- When renaming, search separately for: direct calls, string literals, imports, re-exports, test mocks.

## Data Lineage
- cycle_id = bot execution cycle (core/provenance.py). Separate from forecasts.run_id (model provenance).
- signal_uid bridges signal_log → predictions (signal_log is written before predictions in the cycle).
- prediction_id chains predictions → positions → orders → fills → decision_audit.
- source_env: 'test'|'synthetic'|'backtest'|'paper'|'live'. Learning includes NULL + paper + live.
- cycle_ledger has status='open'/'closed'/'failed' with error_text for crash recovery.
- close_cycle called ONCE in finally block — never double-writes.
- freeze_promotions gates ALL THREE promotion paths (check_strategy_promotion, PromotionLadder, evolve_params).

## Source-env Firewall (hardening phases 2-7)
- ALL learning queries exclude backtest: `AND (source_env IN ('paper','live') OR source_env IS NULL)`
- This applies to: accuracy_stats, confidence_calibration, evolve_params, city_performance, loss_autopsy, collect_forecast_residuals, KnowledgeStore win rates, drift_detector, strategy_promotion.
- Backtest data is research-only. Never flows into production learning or gate decisions.
- forecast_residuals table has source_env column (added via _add_column_if_missing in _migrate_schema).
- IST/ANK removed from CORE_CITIES and _CITY_MAE_PENALTY. Kept in europe cluster (VaR grouping only).
- Canonical functions: is_forecast_stale() and hours_to_settlement() live in risk/guards.py (DST-aware via ZoneInfo). value_entry.py and lifecycle.py delegate to these — never re-implement.
- Production gate is now 17-point checklist. Gate 2 = isolated lock-free smoke test (subprocess + temp DB copy). New: Gate 15 (provider health), Gate 16 (bankroll floor), Gate 17 (forecast freshness).
- Bankroll floor: min_bankroll_floor=100.0 in Params; _execute_order in brain.py rejects orders that would breach it.
- PaperExecutor slippage: depth-proportional. base_spread=max(0.005, price*0.005) + market_impact=min(1.0, size/depth)*0.02. No depth → 0.015 flat impact.
- Morning report: LANE 3=trust split, LANE 4=lead-bucket readiness (flag short/medium < 20 residuals), LANE 5=fresh-row lineage (flag > 24h stale), LANE 6=edge-vs-settlement tracking.

## New Modules (all with fallbacks)
- core/provenance.py — cycle_id, signal_uid, crash-safe status
- learning/conformal.py — conformal width (widen-only, fixed alpha, no edge-LCB)
- learning/contextual_weights.py — MSE-based weights, shrink MSE then normalize, sentinel fallbacks
- learning/drift_detector.py — detect_drift_v2 CUSUM (v1 preserved), stateless with DB persistence
- research/ope.py — direct-method OPE as promotion veto only
- execution_observations table — logs every fill for future slippage modeling

## Test Infrastructure
- tests/helpers/factories.py: canonical fixtures (make_position, make_forecast, etc.)
- ALWAYS use factories for test data — never hand-write position INSERTs
- ALWAYS PRAGMA foreign_keys = OFF in test DBs (factories do this automatically)
- Mock targets: patch at SOURCE module, not import site

## Feature Flags
- use_conformal_overlay=False: computes + logs but doesn't apply. Enable after validation.
- use_contextual_weights=False: computes + logs but doesn't apply. Enable after validation.

## Kill Switch (Phase 0)
- `AUTO_PROMOTION_ENABLED` env var (default `"false"`) gates ALL four auto-promotion paths.
- When false, these are skipped: `load_promoted_params` (main.py), `_maybe_run_autoresearch` (main.py),
  `check_strategy_promotion` (brain.py), `PromotionLadder().evaluate` (brain.py), `evolve_params` (brain.py).
- To restore all paths: `export AUTO_PROMOTION_ENABLED=true`
- Every cycle startup writes one audit row to `system_audit_log` recording the kill-switch state.
- `state/audit.py`: `init_audit_table(conn)` and `write_audit_event(conn, actor, action, ...)`.
  `write_audit_event` NEVER raises — audit failures print to stderr and return -1.
- The `system_audit_log` table is append-only. Never delete rows from it.

## Hooks
- .claude/hooks/syntax-check.sh: runs after every .py edit (PostToolUse)
- .claude/hooks/protect-canonical.sh: blocks deletion of compute_fair_value/_weighted_consensus
- .claude/hooks/post-compact.sh: reinjects critical rules after context compaction

## Data-Driven Findings (April 2026, 3-Day Analysis)
- base_std_f=4.0 is 2.2× too conservative. Conformal predictor gives 1.79°F std with 91.7% coverage (target 90%). Heuristic gives 99.8% coverage (too wide → fair values pulled toward 0.50, edge understated). Do NOT change base_std_f directly — enable conformal overlay once short/medium lead buckets have 20+ residuals each.
- ECMWF is best model: MAE 1.41°F. ICON: 2.01°F. GFS: 2.05°F.
- Walk-forward 94-day: 94.9% win rate, Sharpe 16.96, Brier 0.078 (optimistic — no slippage/impact).
- Exclusions: SEO confirmed (MAE 6.45°F), LA ECMWF added (MAE 7.31°F).
- Rejection funnel: 51.4% "our_side_too_expensive" — market already priced correctly. Healthy filtering.
- Feature flags remain OFF. Conformal promising but 591/623 residuals are in "long" lead bucket. Need 2+ weeks of paper data for short/medium coverage.

<!-- gitnexus:start -->
# GitNexus — Code Intelligence

This project is indexed by GitNexus as **weather_trading_bot** (6163 symbols, 24682 relationships, 300 execution flows). Use the GitNexus MCP tools to understand code, assess impact, and navigate safely.

> If any GitNexus tool warns the index is stale, run `npx gitnexus analyze` in terminal first.

## Always Do

- **MUST run impact analysis before editing any symbol.** Before modifying a function, class, or method, run `gitnexus_impact({target: "symbolName", direction: "upstream"})` and report the blast radius (direct callers, affected processes, risk level) to the user.
- **MUST run `gitnexus_detect_changes()` before committing** to verify your changes only affect expected symbols and execution flows.
- **MUST warn the user** if impact analysis returns HIGH or CRITICAL risk before proceeding with edits.
- When exploring unfamiliar code, use `gitnexus_query({query: "concept"})` to find execution flows instead of grepping. It returns process-grouped results ranked by relevance.
- When you need full context on a specific symbol — callers, callees, which execution flows it participates in — use `gitnexus_context({name: "symbolName"})`.

## When Debugging

1. `gitnexus_query({query: "<error or symptom>"})` — find execution flows related to the issue
2. `gitnexus_context({name: "<suspect function>"})` — see all callers, callees, and process participation
3. `READ gitnexus://repo/weather_trading_bot/process/{processName}` — trace the full execution flow step by step
4. For regressions: `gitnexus_detect_changes({scope: "compare", base_ref: "main"})` — see what your branch changed

## When Refactoring

- **Renaming**: MUST use `gitnexus_rename({symbol_name: "old", new_name: "new", dry_run: true})` first. Review the preview — graph edits are safe, text_search edits need manual review. Then run with `dry_run: false`.
- **Extracting/Splitting**: MUST run `gitnexus_context({name: "target"})` to see all incoming/outgoing refs, then `gitnexus_impact({target: "target", direction: "upstream"})` to find all external callers before moving code.
- After any refactor: run `gitnexus_detect_changes({scope: "all"})` to verify only expected files changed.

## Never Do

- NEVER edit a function, class, or method without first running `gitnexus_impact` on it.
- NEVER ignore HIGH or CRITICAL risk warnings from impact analysis.
- NEVER rename symbols with find-and-replace — use `gitnexus_rename` which understands the call graph.
- NEVER commit changes without running `gitnexus_detect_changes()` to check affected scope.

## Tools Quick Reference

| Tool | When to use | Command |
|------|-------------|---------|
| `query` | Find code by concept | `gitnexus_query({query: "auth validation"})` |
| `context` | 360-degree view of one symbol | `gitnexus_context({name: "validateUser"})` |
| `impact` | Blast radius before editing | `gitnexus_impact({target: "X", direction: "upstream"})` |
| `detect_changes` | Pre-commit scope check | `gitnexus_detect_changes({scope: "staged"})` |
| `rename` | Safe multi-file rename | `gitnexus_rename({symbol_name: "old", new_name: "new", dry_run: true})` |
| `cypher` | Custom graph queries | `gitnexus_cypher({query: "MATCH ..."})` |

## Impact Risk Levels

| Depth | Meaning | Action |
|-------|---------|--------|
| d=1 | WILL BREAK — direct callers/importers | MUST update these |
| d=2 | LIKELY AFFECTED — indirect deps | Should test |
| d=3 | MAY NEED TESTING — transitive | Test if critical path |

## Resources

| Resource | Use for |
|----------|---------|
| `gitnexus://repo/weather_trading_bot/context` | Codebase overview, check index freshness |
| `gitnexus://repo/weather_trading_bot/clusters` | All functional areas |
| `gitnexus://repo/weather_trading_bot/processes` | All execution flows |
| `gitnexus://repo/weather_trading_bot/process/{name}` | Step-by-step execution trace |

## Self-Check Before Finishing

Before completing any code modification task, verify:
1. `gitnexus_impact` was run for all modified symbols
2. No HIGH/CRITICAL risk warnings were ignored
3. `gitnexus_detect_changes()` confirms changes match expected scope
4. All d=1 (WILL BREAK) dependents were updated

## Keeping the Index Fresh

After committing code changes, the GitNexus index becomes stale. Re-run analyze to update it:

```bash
npx gitnexus analyze
```

If the index previously included embeddings, preserve them by adding `--embeddings`:

```bash
npx gitnexus analyze --embeddings
```

To check whether embeddings exist, inspect `.gitnexus/meta.json` — the `stats.embeddings` field shows the count (0 means no embeddings). **Running analyze without `--embeddings` will delete any previously generated embeddings.**

> Claude Code users: A PostToolUse hook handles this automatically after `git commit` and `git merge`.

## CLI

| Task | Read this skill file |
|------|---------------------|
| Understand architecture / "How does X work?" | `.claude/skills/gitnexus/gitnexus-exploring/SKILL.md` |
| Blast radius / "What breaks if I change X?" | `.claude/skills/gitnexus/gitnexus-impact-analysis/SKILL.md` |
| Trace bugs / "Why is X failing?" | `.claude/skills/gitnexus/gitnexus-debugging/SKILL.md` |
| Rename / extract / split / refactor | `.claude/skills/gitnexus/gitnexus-refactoring/SKILL.md` |
| Tools, resources, schema reference | `.claude/skills/gitnexus/gitnexus-guide/SKILL.md` |
| Index, status, clean, wiki CLI commands | `.claude/skills/gitnexus/gitnexus-cli/SKILL.md` |
| Work in the Tests area (2861 symbols) | `.claude/skills/generated/tests/SKILL.md` |
| Work in the Scripts area (328 symbols) | `.claude/skills/generated/scripts/SKILL.md` |
| Work in the Dashboard area (49 symbols) | `.claude/skills/generated/dashboard/SKILL.md` |
| Work in the Research area (47 symbols) | `.claude/skills/generated/research/SKILL.md` |
| Work in the Learning area (39 symbols) | `.claude/skills/generated/learning/SKILL.md` |
| Work in the Experiments area (24 symbols) | `.claude/skills/generated/experiments/SKILL.md` |
| Work in the Sidecars area (14 symbols) | `.claude/skills/generated/sidecars/SKILL.md` |
| Work in the Opportunity area (7 symbols) | `.claude/skills/generated/opportunity/SKILL.md` |
| Work in the Risk area (6 symbols) | `.claude/skills/generated/risk/SKILL.md` |
| Work in the Strategy_router area (5 symbols) | `.claude/skills/generated/strategy-router/SKILL.md` |
| Work in the Clients area (5 symbols) | `.claude/skills/generated/clients/SKILL.md` |
| Work in the State area (4 symbols) | `.claude/skills/generated/state/SKILL.md` |

<!-- gitnexus:end -->
