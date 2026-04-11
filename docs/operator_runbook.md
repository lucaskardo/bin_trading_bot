# Operator Runbook

## Daily paper-trading workflow

1. Run API smoke checks:
   - `python scripts/smoke_kalshi.py`
   - `python scripts/smoke_polymarket.py`
2. Run reconciliation preview:
   - `python scripts/smoke_reconciliation.py --exchange all`
3. Start paper trading with dashboard:
   - `python main.py --paper --dashboard`
4. Review dashboard panels:
   - Decision cockpit
   - Truth metrics
   - Portfolio risk
   - Revision audit
5. Review any reconciliation discrepancies before trusting paper PnL.

## Before enabling live capital

1. All smoke scripts pass.
2. Reconciliation preview reports zero critical discrepancies.
3. Dashboard health and source freshness look normal.
4. Recent paper Sharpe and Brier are within configured gates.
5. No stale-feed, calibration-drift, or drawdown kill-switch conditions are active.

## Gate A clean-corpus status

- Phase: `clean_corpus_gate_a_readiness`
- Clean-corpus rule: prefer `source_env='public_capture'`; exclude `markets_json='[]'`; legacy fallback only if needed with `capture_scope='full_market_observation'`, `cycle_number >= 999011`, `markets_json != '[]'`
- Current blocker: no clean `public_capture` city/date pair has reached settlement time yet; as of `2026-04-11`, the clean public-capture target dates start at `2026-04-11`
- Next allowed step: after the first clean `public_capture` target date passes, populate `paper_bot.db:settlement_cache` for the matching city/date pairs and rerun `python scripts/experiment_diagnostic.py --gatea-readiness --json`

## Incident handling

### Feed stale or source drift
- Halt new entries.
- Check `/api/source_health`.
- Re-run smoke scripts.

### Reconciliation discrepancy
- Run `python scripts/smoke_reconciliation.py --exchange all`.
- If critical, investigate DB/exchange mismatch before continuing.
- Only use `--auto-correct` after reviewing the preview output.

### Paper/live divergence
- Check `decision_audit`, `predictions`, `fills`, and dashboard truth metrics.
- Confirm current params and calibration profiles.
