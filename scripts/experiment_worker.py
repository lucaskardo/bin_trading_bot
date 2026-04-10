#!/usr/bin/env python3
"""
Shadow league worker — runs OUTSIDE brain.py.

Usage:
  python3 scripts/experiment_worker.py              # one pass
  python3 scripts/experiment_worker.py --loop        # continuous (30min)
  python3 scripts/experiment_worker.py --status      # shadow book standings
  python3 scripts/experiment_worker.py --apply ID    # apply a proposed promotion
  python3 scripts/experiment_worker.py --revert ID REASON  # emergency revert
"""

from __future__ import annotations

import sys
import os
import fcntl
import atexit
import time
import json
import argparse
from datetime import datetime, timezone, timedelta
from pathlib import Path

# Ensure project root is on path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runtime.repo_env import load_repo_env

from experiments.shadow import (
    init_shadow_tables,
    compute_effective_champion,
    get_or_create_season,
    ensure_shadow_books,
    evaluate_snapshot_for_books,
    settle_shadow_decisions,
    check_promotion_eligibility,
    propose_promotion,
    apply_promotion,
    emergency_revert,
    is_feedback_enabled,
    EPOCH_CYCLES,
)
from experiments.frontier import settle_frontier_decisions
from experiments.atlas import init_atlas_tables, update_atlas
from core.provenance import params_hash
from experiments.storage import EXPERIMENT_DB_PATH, init_experiment_db

REPO_ENV_STATUS = load_repo_env()

PAPER_DB_PATH = Path("data/paper_bot.db")
WORKER_PID_PATH = Path("data/experiment_worker.pid")
LOOP_INTERVAL_S = 1800
_PRUNE_SENTINEL = Path("data/.last_eval_prune")


def prune_old_eval_decisions(experiment_conn, max_age_days: int = 30) -> int:
    """Delete eval-replay rows older than max_age_days. NEVER touches other variant_ids."""
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    cur = experiment_conn.execute(
        "DELETE FROM experiment_decisions "
        "WHERE variant_id IN ('paper_eval','paper_explore') AND created_at < ?",
        (cutoff_iso,),
    )
    experiment_conn.commit()
    return cur.rowcount


def _open_official_conn():
    from state.db import _open_connection
    return _open_connection(PAPER_DB_PATH)


def _close_quietly(conn) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


def _acquire_worker_lock():
    WORKER_PID_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = open(WORKER_PID_PATH, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.seek(0)
        existing = fh.read().strip()
        if existing:
            print(f"[worker] another instance already running (pid={existing})", file=sys.stderr)
        else:
            print("[worker] another instance already running", file=sys.stderr)
        raise SystemExit(0)

    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def _cleanup_worker_pidfile() -> None:
    try:
        if WORKER_PID_PATH.exists():
            current = WORKER_PID_PATH.read_text().strip()
            if current == str(os.getpid()):
                WORKER_PID_PATH.unlink()
    except Exception:
        pass


def do_worker_pass(experiment_conn, official_conn) -> dict:
    if not os.environ.get("EXPERIMENT_INFRASTRUCTURE_ENABLED", "true").lower() == "true":
        print("[worker] EXPERIMENT_INFRASTRUCTURE_ENABLED=false — skipping")
        return {"skipped": True}

    if not is_feedback_enabled():
        print("[worker] EXPERIMENT_FEEDBACK_ENABLED=0 — skipping")
        return {"skipped": True}

    init_shadow_tables(experiment_conn)

    champion = compute_effective_champion(official_conn)
    champ_hash = params_hash(champion)

    # Get latest cycle number from snapshots
    row = experiment_conn.execute(
        "SELECT MAX(cycle_number) FROM experiment_snapshots"
    ).fetchone()
    current_cycle = row[0] or 0

    season_id = get_or_create_season(experiment_conn, champ_hash, current_cycle)
    ensure_shadow_books(experiment_conn, season_id, champ_hash, current_cycle)

    # Process unprocessed snapshots (batch of 20)
    snapshots = experiment_conn.execute(
        "SELECT * FROM experiment_snapshots WHERE processed_at IS NULL ORDER BY cycle_number ASC LIMIT 20"
    ).fetchall()

    processed = 0
    for snap in snapshots:
        snap_dict = dict(snap)
        try:
            evaluate_snapshot_for_books(experiment_conn, snap_dict, champion, season_id)
            processed += 1
        except Exception as exc:
            print(f"[worker] evaluate_snapshot failed for {snap_dict.get('snapshot_id')}: {exc}", file=sys.stderr)

    # Settle decisions
    settled = settle_shadow_decisions(experiment_conn, official_conn)
    try:
        frontier_settled = settle_frontier_decisions(experiment_conn, official_conn)
        print(f"[worker] frontier settled: {frontier_settled}")
    except Exception as exc:
        print(f"[worker] settle_frontier_decisions failed: {exc}", file=sys.stderr)
        frontier_settled = 0

    # Segment performance (Phase 5 — graceful if not yet implemented)
    seg_written = 0
    try:
        from learning.segment_performance import compute_segment_performance
        for src in ("paper_explore", "paper_eval"):
            seg_written += compute_segment_performance(experiment_conn, src)
        print(f"[worker] segment_performance updated: {seg_written} rows")
    except ImportError:
        print("[worker] phase 5 not yet implemented — skip segment_performance", file=sys.stderr)
    except Exception as exc:
        print(f"[worker] compute_segment_performance failed: {exc}", file=sys.stderr)

    # Retention sweep — at most once per 24h
    pruned = 0
    _should_prune = True
    if _PRUNE_SENTINEL.exists():
        try:
            last = datetime.fromisoformat(_PRUNE_SENTINEL.read_text().strip())
            if (datetime.now(timezone.utc) - last).total_seconds() < 86400:
                _should_prune = False
        except Exception:
            pass
    if _should_prune:
        pruned = prune_old_eval_decisions(experiment_conn)
        _PRUNE_SENTINEL.write_text(datetime.now(timezone.utc).isoformat())
        print(f"[worker] pruned {pruned} old eval decisions")

    # Update atlas every 5th cycle
    atlas_updated = 0
    if current_cycle % 5 == 0:
        try:
            init_atlas_tables(experiment_conn)
            atlas_updated = update_atlas(experiment_conn)
            print(f"[worker] atlas updated: {atlas_updated} cells")
        except Exception as exc:
            print(f"[worker] update_atlas failed: {exc}", file=sys.stderr)

    # Check proposal window
    cycles_into_season = current_cycle % EPOCH_CYCLES if EPOCH_CYCLES > 0 else 0
    in_proposal_window = cycles_into_season >= (EPOCH_CYCLES - 5)

    proposed = []
    if in_proposal_window:
        books = experiment_conn.execute(
            "SELECT id, param_name, param_value, settled_total, status FROM shadow_books "
            "WHERE season_id=? AND status='ACTIVE'",
            (season_id,),
        ).fetchall()
        for book in books:
            if book[3] < 40:
                continue
            eligibility = check_promotion_eligibility(
                experiment_conn, book[0], current_cycle, season_id
            )
            if eligibility["eligible"]:
                ledger_id = propose_promotion(experiment_conn, book[0], season_id)
                print(
                    f"[worker] PROPOSED: {book[1]}→{book[2]}, "
                    f"ledger_id={ledger_id}"
                )
                proposed.append({"book_id": book[0], "ledger_id": ledger_id})

    # Check for pending proposals at season boundary
    pending = experiment_conn.execute(
        "SELECT id, book_id, param_name, new_value FROM promotion_ledger "
        "WHERE season_id=? AND status='PROPOSED'",
        (season_id,),
    ).fetchall()
    for p in pending:
        print(
            f"[worker] Promotion PROPOSED for next season: {p[2]}→{p[3]}. "
            f"Run --apply {p[0]} to activate."
        )

    return {
        "season_id": season_id,
        "champion_hash": champ_hash,
        "current_cycle": current_cycle,
        "snapshots_processed": processed,
        "decisions_settled": settled,
        "frontier_settled": frontier_settled,
        "seg_written": seg_written,
        "pruned_eval_rows": pruned,
        "atlas_updated": atlas_updated,
        "proposals": proposed,
    }


def print_status(experiment_conn) -> None:
    init_shadow_tables(experiment_conn)

    season = experiment_conn.execute(
        "SELECT season_id, champion_params_hash, started_at_cycle FROM league_seasons WHERE status='ACTIVE' LIMIT 1"
    ).fetchone()
    if season is None:
        print("No active season.")
        return

    print(f"\n=== Season {season[0]} ===")
    print(f"  Champion hash: {season[1]}")
    print(f"  Started at cycle: {season[2]}")

    books = experiment_conn.execute(
        "SELECT id, status, settled_total, settled_won, running_pnl FROM shadow_books WHERE season_id=?",
        (season[0],),
    ).fetchall()

    print(f"\n{'Book':<25} {'Status':<22} {'Settled':>7} {'WR':>6} {'PnL':>9} {'Diff':>6}")
    print("-" * 83)
    for book in books:
        wr = (book[3] / max(book[2], 1)) * 100
        # Count decisions that differ from champion
        diff_count = experiment_conn.execute(
            "SELECT COUNT(*) FROM shadow_decisions WHERE book_id=? AND decision!=champion_decision",
            (book[0],),
        ).fetchone()[0]
        total_decisions = experiment_conn.execute(
            "SELECT COUNT(*) FROM shadow_decisions WHERE book_id=?",
            (book[0],),
        ).fetchone()[0]
        diff_note = f"{diff_count}/{total_decisions}" if total_decisions > 0 else "n/a"
        if total_decisions > 0 and diff_count == 0:
            diff_note += " (0%!)"
        print(
            f"{book[0]:<25} {book[1]:<22} "
            f"{book[2]:>7} {wr:>5.1f}% {book[4]:>9.2f} {diff_note:>6}"
        )

    pending = experiment_conn.execute(
        "SELECT id, param_name, new_value, apply_at_season FROM promotion_ledger WHERE status='PROPOSED'"
    ).fetchall()
    if pending:
        print("\n=== Pending Proposals ===")
        for p in pending:
            print(
                f"  [{p[0]}] {p[1]} → {p[2]} "
                f"(apply_at_season={p[3]})"
            )


def main():
    _worker_lock_fh = _acquire_worker_lock()
    atexit.register(_cleanup_worker_pidfile)

    parser = argparse.ArgumentParser(description="Shadow league worker")
    parser.add_argument("--loop", action="store_true", help="Run continuously every 30min")
    parser.add_argument("--status", action="store_true", help="Print league standings")
    parser.add_argument("--apply", metavar="ID", help="Apply a proposed promotion")
    parser.add_argument("--revert", nargs=2, metavar=("ID", "REASON"), help="Emergency revert")
    args = parser.parse_args()

    experiment_conn = init_experiment_db(EXPERIMENT_DB_PATH)

    if args.status:
        print_status(experiment_conn)
        return

    if args.apply:
        apply_promotion(experiment_conn, args.apply)
        print(f"[worker] Promotion {args.apply} applied.")
        return

    if args.revert:
        ledger_id, reason = args.revert
        emergency_revert(experiment_conn, ledger_id, reason)
        print(f"[worker] Emergency revert {ledger_id}: {reason}")
        return

    if args.loop:
        while True:
            official_conn = None
            try:
                official_conn = _open_official_conn()
                summary = do_worker_pass(experiment_conn, official_conn)
                print(f"[worker] pass complete: {json.dumps(summary, default=str)}")
            except Exception as exc:
                print(f"[worker] pass failed: {exc}", file=sys.stderr)
            finally:
                _close_quietly(official_conn)
            time.sleep(LOOP_INTERVAL_S)
    else:
        official_conn = None
        try:
            official_conn = _open_official_conn()
            summary = do_worker_pass(experiment_conn, official_conn)
            print(f"[worker] pass complete: {json.dumps(summary, default=str)}")
        finally:
            _close_quietly(official_conn)


if __name__ == "__main__":
    main()
