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
- Current blocker: clean `public_capture` rows have matured target dates, but no matching settled city/date pair exists in `paper_bot.db:settlement_cache` yet; as of `2026-04-11`, clean public-capture target dates span `2026-04-11` to `2026-04-13`
- Next allowed step: fetch official settlement truth for the matured clean `public_capture` city/date pairs, populate `paper_bot.db:settlement_cache`, and rerun `python scripts/experiment_diagnostic.py --gatea-readiness --json`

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
