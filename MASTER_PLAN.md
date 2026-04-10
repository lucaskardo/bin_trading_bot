# MASTER_PLAN.md

## Working-Copy Reality Check

- This development copy is `/Users/lucaskay/Desktop/weather_bin_bot_sprint1_dev`.
- The copy is not a Git worktree in its current form, so Git-based GitNexus CLI checks are unavailable here.
- `SPRINT1_HANDOFF.md` is not present in this copy.

## Sprint 1 Scope Confirmed Against Repo

Sprint 1 should stay additive and passive:

- Do not redesign `strategy_router/brain.py`.
- Do not broadly redesign `state/db.py`.
- Use experiment-platform storage only.
- Capture must be best-effort and non-blocking.
- Stop at the first seam needed for passive full-market observation capture.

## Actual Repo Seam

The current capture path is:

1. `strategy_router/brain.py` builds a frontier snapshot.
2. `experiments/types.py:build_frontier_snapshot()` hardcodes `capture_scope="core_only"`.
3. The same builder filters `markets` down to only tickers present in `signals`.
4. `experiments/storage.py` already persists arbitrary `capture_scope` text.

That means the first safe Sprint 1 seam is not a Brain rewrite or DB redesign. It is adding builder support for a passive full-market observation capture scope while preserving current core-only behavior.

## First Red Step

Add a failing test that proves a new snapshot build mode can:

- accept a full-market observation capture scope, and
- preserve non-signal markets in experiment-platform storage.

Do not implement the seam in this sweep.
