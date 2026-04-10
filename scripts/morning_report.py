#!/usr/bin/env python3
"""Morning report: Lane 1 (runtime integrity) + Lane 2 (evidence quality) summary."""

import argparse
import sqlite3
import sys
from datetime import datetime, timezone


def run_report(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    print(f"{'='*60}")
    print(f"  MORNING REPORT — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"  DB: {db_path}")
    print(f"{'='*60}")

    issues = []

    # ── LANE 1: Runtime Integrity ────────────────────────────────
    print("\n── LANE 1: Runtime Integrity ──")

    total_cycles = conn.execute("SELECT COUNT(*) FROM cycle_ledger").fetchone()[0]
    closed = conn.execute("SELECT COUNT(*) FROM cycle_ledger WHERE status='closed'").fetchone()[0]
    failed = conn.execute("SELECT COUNT(*) FROM cycle_ledger WHERE status='failed'").fetchone()[0]
    success_rate = (closed / total_cycles * 100) if total_cycles else 0
    print(f"  Cycles total:       {total_cycles}")
    print(f"  Cycles closed:      {closed}  ({success_rate:.0f}% success)")
    print(f"  Cycles failed:      {failed}")
    if total_cycles > 0 and success_rate < 90:
        issues.append(f"Cycle success rate low: {success_rate:.0f}%")

    # Last cycle component health
    last_cycle_row = conn.execute(
        "SELECT cycle_number FROM cycle_health ORDER BY timestamp DESC LIMIT 1"
    ).fetchone()
    last_cycle_num = last_cycle_row[0] if last_cycle_row else None
    if last_cycle_num is not None:
        ch_rows = conn.execute(
            "SELECT component, status FROM cycle_health WHERE cycle_number=? ORDER BY component",
            (last_cycle_num,)
        ).fetchall()
        unique_components = {r["component"]: r["status"] for r in ch_rows}
        healthy_statuses = {"ok", "ran"}
        neutral_prefixes = ("skipped",)
        ch_ok = sum(1 for s in unique_components.values() if s in healthy_statuses)
        ch_total = len(unique_components)
        ch_failed = [
            (c, s) for c, s in unique_components.items()
            if s not in healthy_statuses and not any(str(s).startswith(p) for p in neutral_prefixes)
        ]
        print(f"  Last cycle #{last_cycle_num} health: {ch_ok}/{ch_total} components healthy")
        for c, s in ch_failed:
            print(f"    FAIL {c}: {s}")
            issues.append(f"Cycle health fail: {c}={s}")
        # Pct of cycles with no actual failures in Step 8
        all_cycles = conn.execute("SELECT DISTINCT cycle_number FROM cycle_health").fetchall()
        healthy_cycles = 0
        for (cn,) in all_cycles:
            fails = conn.execute(
                "SELECT COUNT(*) FROM cycle_health WHERE cycle_number=? AND status NOT IN ('ok','ran') AND status NOT LIKE 'skipped%'", (cn,)
            ).fetchone()[0]
            if fails == 0:
                healthy_cycles += 1
        pct_healthy = (healthy_cycles / len(all_cycles) * 100) if all_cycles else 0
        print(f"  % cycles all-healthy Step 8: {pct_healthy:.0f}%")
    else:
        print("  No cycle_health data yet")
        issues.append("No cycle_health data")

    # Bankroll + positions
    br = conn.execute("SELECT bankroll, total_pnl FROM portfolio WHERE id=1").fetchone()
    if br:
        print(f"  Bankroll:           ${br['bankroll']:.2f}")
        print(f"  Total PnL:          ${br['total_pnl']:.2f}")
    open_pos = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"
    ).fetchone()[0]
    print(f"  Positions open:     {open_pos}")

    closed_statuses = ["WON", "LOST", "EXITED_CONVERGENCE", "EXITED_STOP", "EXITED_PRE_SETTLEMENT"]
    total_realized = 0.0
    print(f"  Closed positions:")
    for st in closed_statuses:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(realized_pnl),0) FROM positions WHERE status=?", (st,)
        ).fetchone()
        cnt, pnl = row[0], row[1]
        total_realized += pnl
        print(f"    {st:<24} {cnt:>4}  PnL ${pnl:.2f}")
    print(f"  Total realized PnL: ${total_realized:.2f}")

    # Top errors
    top_errors = conn.execute(
        "SELECT error_type, COUNT(*) as cnt FROM error_journal GROUP BY error_type ORDER BY cnt DESC LIMIT 5"
    ).fetchall()
    if top_errors:
        print(f"  Top errors:")
        for e in top_errors:
            print(f"    {e['error_type']}: {e['cnt']}")

    # Provider health (from most recent overnight log)
    import glob as _glob
    import os
    from pathlib import Path
    _logs = sorted(_glob.glob("data/overnight_*.log"), key=os.path.getmtime, reverse=True)
    if _logs:
        try:
            _log_text = Path(_logs[0]).read_text(errors="replace")
            _ssl = _log_text.count("SSLError") + _log_text.count("SSL:")
            _arome = _log_text.count("AROME fetch failed")
            _null = _log_text.count("null high temp") + _log_text.count("null temp")
            print(f"  Provider health ({Path(_logs[0]).name}):")
            print(f"    SSL/connection errors: {_ssl}")
            print(f"    AROME 400s: {_arome}")
            print(f"    Null temperatures: {_null}")
        except Exception:
            pass

    # ── LANE 2: Evidence Quality ─────────────────────────────────
    print("\n── LANE 2: Evidence Quality ──")

    # Signal lineage
    sig_total = conn.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
    sig_with_cid = conn.execute("SELECT COUNT(*) FROM signal_log WHERE cycle_id IS NOT NULL").fetchone()[0]
    sig_pct = (sig_with_cid / sig_total * 100) if sig_total else 100
    print(f"  Signal lineage:     {sig_with_cid}/{sig_total} with cycle_id ({sig_pct:.0f}%)")
    if sig_total > 0 and sig_with_cid == 0:
        issues.append("Signal lineage broken: no cycle_id in signal_log")

    # Forecast residuals
    fr_count = conn.execute("SELECT COUNT(*) FROM forecast_residuals").fetchone()[0]
    sc_count = conn.execute("SELECT COUNT(*) FROM settlement_cache").fetchone()[0]
    # Accumulation rate: residuals per settlement
    resid_rate = (fr_count / sc_count) if sc_count > 0 else 0
    print(f"  Forecast residuals: {fr_count} (settlements={sc_count}, rate={resid_rate:.1f}/settlement)")

    # Execution observations
    eo_count = conn.execute("SELECT COUNT(*) FROM execution_observations").fetchone()[0]
    print(f"  Exec observations:  {eo_count}")

    # Drift streams (schema: n_updates, no burn_in_n column)
    ds_total = conn.execute("SELECT COUNT(*) FROM drift_stream_state").fetchone()[0]
    ds_active = conn.execute(
        "SELECT COUNT(*) FROM drift_stream_state WHERE n_updates >= 30"
    ).fetchone()[0]
    print(f"  Drift streams:      {ds_total} total, {ds_active} with 30+ updates (burn-in proxy)")

    # Contextual weights
    cw_count = conn.execute("SELECT COUNT(*) FROM contextual_model_weights").fetchone()[0]
    # How many unique cities in accuracy_stats
    acc_cities = conn.execute(
        "SELECT COUNT(DISTINCT city) FROM accuracy_stats"
    ).fetchone()[0]
    cw_pct = (cw_count / acc_cities * 100) if acc_cities > 0 else 0
    print(f"  Contextual weights: {cw_count} rows ({cw_pct:.0f}% coverage vs {acc_cities} accuracy cities)")

    # Stale exit rate
    _stale = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE exit_reason='stale_forecast'"
    ).fetchone()[0]
    _total_exits = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE exit_reason IS NOT NULL"
    ).fetchone()[0]
    if _total_exits > 0:
        _stale_pct = _stale / _total_exits * 100
        print(f"  Stale exit rate (lifetime): {_stale_pct:.1f}% ({_stale}/{_total_exits})")
        if _stale_pct > 15:
            issues.append(f"High stale exit rate: {_stale_pct:.0f}%")

    # PnL concentration check
    _city_pnl = conn.execute('''
        SELECT city, COALESCE(SUM(realized_pnl),0) as pnl
        FROM positions WHERE realized_pnl IS NOT NULL
        GROUP BY city ORDER BY ABS(pnl) DESC LIMIT 1
    ''').fetchone()
    if _city_pnl:
        _total_abs_pnl = conn.execute(
            'SELECT COALESCE(SUM(ABS(realized_pnl)),0) FROM positions WHERE realized_pnl IS NOT NULL'
        ).fetchone()[0]
        if _total_abs_pnl > 0:
            _conc = abs(_city_pnl['pnl']) / _total_abs_pnl * 100
            if _conc > 40:
                issues.append(f"City concentration: {_city_pnl['city']} = {_conc:.0f}% of total PnL")

    # ── LANE 3: Trust Split ─────────────────────────────────────
    print("\n── LANE 3: Trust Split ──")
    try:
        for tbl in ("positions", "forecasts", "predictions"):
            try:
                paper = conn.execute(
                    f"SELECT COUNT(*) FROM {tbl} WHERE source_env IN ('paper','live')"
                ).fetchone()[0]
                legacy = conn.execute(
                    f"SELECT COUNT(*) FROM {tbl} WHERE source_env IS NULL"
                ).fetchone()[0]
                backtest = conn.execute(
                    f"SELECT COUNT(*) FROM {tbl} WHERE source_env = 'backtest'"
                ).fetchone()[0]
                print(f"  {tbl:<14} paper+live={paper}, legacy(NULL)={legacy}, backtest={backtest}")
            except Exception:
                print(f"  {tbl:<14} (unavailable)")
    except Exception:
        pass

    # ── LANE 4: Lead-Bucket Readiness ───────────────────────────
    print("\n── LANE 4: Lead-Bucket Readiness ──")
    BUCKET_MIN = 20
    try:
        buckets = conn.execute(
            "SELECT lead_bucket, COUNT(*) as n FROM forecast_residuals GROUP BY lead_bucket"
        ).fetchall()
        bucket_map = {r["lead_bucket"]: r["n"] for r in buckets}
        for bkt in ("short", "medium", "long"):
            n = bucket_map.get(bkt, 0)
            status = "ready" if n >= BUCKET_MIN else ("sparse" if n > 0 else "not trusted")
            flag = " *** FLAG ***" if bkt in ("short", "medium") and n < BUCKET_MIN else ""
            print(f"  {bkt:<8} residuals: {n:>4}  [{status}]{flag}")
            if bkt in ("short", "medium") and n < BUCKET_MIN:
                issues.append(f"Lead-bucket '{bkt}' has only {n} residuals (need {BUCKET_MIN})")
    except Exception:
        print("  forecast_residuals unavailable")

    # ── LANE 5: Fresh-Row Lineage ────────────────────────────────
    print("\n── LANE 5: Fresh-Row Lineage ──")
    STALE_HOURS = 24
    try:
        now_utc = datetime.now(timezone.utc)
        for tbl, ts_col in [
            ("predictions", "created_at"),
            ("positions", "opened_at"),
            ("orders", "created_at"),
            ("fills", "filled_at"),
            ("forecasts", "fetched_at"),
        ]:
            try:
                row = conn.execute(
                    f"SELECT MAX({ts_col}) as newest FROM {tbl}"
                ).fetchone()
                newest_str = row["newest"] if row else None
                if newest_str:
                    try:
                        newest = datetime.fromisoformat(newest_str)
                        if newest.tzinfo is None:
                            newest = newest.replace(tzinfo=timezone.utc)
                        age_h = (now_utc - newest).total_seconds() / 3600
                        flag = " *** STALE ***" if age_h > STALE_HOURS else ""
                        print(f"  {tbl:<14} newest {age_h:.1f}h ago{flag}")
                        if age_h > STALE_HOURS:
                            issues.append(f"{tbl} newest row is {age_h:.0f}h old (> {STALE_HOURS}h)")
                    except Exception:
                        print(f"  {tbl:<14} (parse error: {newest_str[:20]})")
                else:
                    print(f"  {tbl:<14} no rows")
            except Exception:
                print(f"  {tbl:<14} (unavailable)")
    except Exception:
        pass

    # ── LANE 6: Edge-vs-Settlement Tracking ─────────────────────
    print("\n── LANE 6: Edge-vs-Settlement Tracking ──")
    try:
        won_lost = conn.execute(
            """SELECT
               COUNT(*) as n,
               AVG(CASE WHEN status='WON' THEN 1.0 ELSE 0.0 END) as win_rate,
               AVG(edge_at_entry) as avg_edge
               FROM positions
               WHERE status IN ('WON','LOST')
               AND (source_env IN ('paper','live') OR source_env IS NULL)"""
        ).fetchone()
        if won_lost and won_lost["n"] > 0:
            n = won_lost["n"]
            wr = won_lost["win_rate"] or 0.0
            avg_edge = won_lost["avg_edge"] or 0.0
            print(f"  Settlements: {n} (paper/live)")
            print(f"  Win rate: {wr:.1%}   Avg edge at entry: {avg_edge:.3f}")
            # Forecast MAE from accuracy_stats
            mae_row = conn.execute(
                "SELECT AVG(mae) as avg_mae FROM accuracy_stats"
            ).fetchone()
            if mae_row and mae_row["avg_mae"]:
                print(f"  Avg forecast MAE: {mae_row['avg_mae']:.2f}°F")
        else:
            print("  No paper settlements yet")
    except Exception:
        print("  (unavailable)")

    # ── City/Model Governance ────────────────────────────────────
    try:
        from shared.city_governance import pending_reviews
        overdue = pending_reviews()
        if overdue:
            print(f"\n── GOVERNANCE: {len(overdue)} exclusion(s) past review date ──")
            for e in overdue:
                scope = f"model={e['model']}" if e["scope"] == "model" else "city"
                print(f"  REVIEW {e['city']} ({scope}) — added {e['added']}, "
                      f"review was due {e['review_after']}: {e['rationale']}")
            issues.append(f"{len(overdue)} governance exclusion(s) past review date")
    except Exception:
        pass

    # ── VERDICT ─────────────────────────────────────────────────
    print(f"\n{'='*60}")
    if not issues:
        print("  VERDICT: HEALTHY")
    else:
        print("  VERDICT: ISSUES FOUND")
        for i in issues:
            print(f"    -> {i}")
    print(f"{'='*60}\n")

    conn.close()
    if issues:
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Morning report for overnight paper loop")
    parser.add_argument("--db", default="data/paper_bot.db")
    args = parser.parse_args()
    run_report(args.db)
