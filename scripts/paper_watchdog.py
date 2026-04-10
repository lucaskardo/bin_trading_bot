"""
Paper loop watchdog — self-healing monitor.

Usage:
    python3 scripts/paper_watchdog.py            # single health check + restart if needed
    python3 scripts/paper_watchdog.py --loop     # continuous (60s poll)
    python3 scripts/paper_watchdog.py --self-test  # dry-run smoke test before starting

Checks (all must pass):
  1. Process alive  — PID in data/bot.pid is running
  2. Log activity   — log file grew in last 10 minutes
  3. Forecast freshness — at least one forecast < 2h old in paper DB
  4. Bankroll positive — portfolio bankroll > 0
  5. Stale-exit rate  — stale_forecast exits < 30% of recent 20 exits

If any check fails: logs to data/watchdog.log and restarts the paper loop.
"""

from __future__ import annotations

import argparse
import os
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ── Paths ──────────────────────────────────────────────────────────────────────
_ROOT = Path(__file__).parent.parent
_PID_FILE = _ROOT / "data" / "bot.pid"
_PAPER_DB = _ROOT / "data" / "paper_bot.db"
_LOG_GLOB_PATTERN = "data/overnight_*.log"
_WATCHDOG_LOG = _ROOT / "data" / "watchdog.log"
_LOOP_CMD = [sys.executable, "-u", str(_ROOT / "main.py"), "--paper", "--loop"]

# Thresholds
_FORECAST_STALE_HOURS = 6.5   # aligned to the 6h forecast cache TTL with small jitter buffer
_LOG_STALE_MINUTES = 10        # alert if log hasn't grown in 10m
_STALE_EXIT_RATE_LIMIT = 0.30  # alert if >30% of recent exits are stale_forecast
_RECENT_EXIT_WINDOW = 20       # number of recent exits to check


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _wlog(msg: str) -> None:
    line = f"[{_ts()}] {msg}"
    print(line, flush=True)
    try:
        with open(_WATCHDOG_LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ── Individual checks ─────────────────────────────────────────────────────────

def check_process_alive() -> tuple[bool, str]:
    """Return (ok, detail)."""
    if not _PID_FILE.exists():
        return False, "no bot.pid file"
    try:
        pid = int(_PID_FILE.read_text().strip())
    except (ValueError, OSError):
        return False, "bot.pid unreadable"
    try:
        os.kill(pid, 0)   # signal 0 = existence check
        return True, f"pid={pid} alive"
    except ProcessLookupError:
        return False, f"pid={pid} not running"
    except PermissionError:
        return True, f"pid={pid} alive (permission denied for kill, but process exists)"


def check_log_activity() -> tuple[bool, str]:
    """Return (ok, detail) — True if the most recently updated overnight log grew recently.

    Choose the active log by modification time, not lexicographic filename order.
    Names like overnight_optimized.log sort after date-stamped files and caused
    false watchdog restarts even while the current paper loop was healthy.
    """
    import glob
    logs = glob.glob(str(_ROOT / _LOG_GLOB_PATTERN))
    if not logs:
        return False, "no overnight log files found"
    try:
        latest = max(logs, key=os.path.getmtime)
        mtime = os.path.getmtime(latest)
        age_minutes = (time.time() - mtime) / 60
        if age_minutes > _LOG_STALE_MINUTES:
            return False, f"{Path(latest).name} last modified {age_minutes:.1f}m ago"
        return True, f"{Path(latest).name} modified {age_minutes:.1f}m ago"
    except OSError as e:
        return False, f"cannot stat log: {e}"


def check_forecast_freshness() -> tuple[bool, str]:
    """Return (ok, detail) — True if any forecast < 2h old."""
    if not _PAPER_DB.exists():
        return False, "paper_bot.db not found"
    try:
        conn = sqlite3.connect(str(_PAPER_DB))
        conn.row_factory = sqlite3.Row
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=_FORECAST_STALE_HOURS)).isoformat()
        fresh = conn.execute(
            "SELECT COUNT(*) FROM forecasts WHERE fetched_at > ?", (cutoff,)
        ).fetchone()[0]
        most_recent = conn.execute(
            "SELECT fetched_at FROM forecasts ORDER BY fetched_at DESC LIMIT 1"
        ).fetchone()
        conn.close()
        if fresh == 0:
            age = "unknown"
            if most_recent:
                try:
                    ts = datetime.fromisoformat(most_recent["fetched_at"])
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    age = f"{(datetime.now(timezone.utc) - ts).total_seconds() / 3600:.1f}h ago"
                except Exception:
                    pass
            return False, f"0 forecasts < {_FORECAST_STALE_HOURS}h old (newest: {age})"
        return True, f"{fresh} forecasts < {_FORECAST_STALE_HOURS}h old"
    except Exception as e:
        return False, f"DB error: {e}"


def check_bankroll() -> tuple[bool, str]:
    """Return (ok, detail)."""
    if not _PAPER_DB.exists():
        return False, "paper_bot.db not found"
    try:
        conn = sqlite3.connect(str(_PAPER_DB))
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT bankroll FROM portfolio WHERE id=1").fetchone()
        conn.close()
        if row is None:
            return False, "portfolio row not found"
        bankroll = float(row["bankroll"])
        if bankroll <= 0:
            return False, f"bankroll=${bankroll:.2f} (depleted)"
        return True, f"bankroll=${bankroll:.2f}"
    except Exception as e:
        return False, f"DB error: {e}"


def check_stale_exit_rate() -> tuple[bool, str]:
    """Return (ok, detail) — True if stale_forecast exit rate < 30% of recent exits."""
    if not _PAPER_DB.exists():
        return True, "paper_bot.db not found (skipping)"
    try:
        conn = sqlite3.connect(str(_PAPER_DB))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT exit_reason FROM positions WHERE exit_reason IS NOT NULL "
            "ORDER BY updated_at DESC LIMIT ?",
            (_RECENT_EXIT_WINDOW,),
        ).fetchall()
        conn.close()
        if not rows:
            return True, "no exits yet"
        n_total = len(rows)
        if n_total < _RECENT_EXIT_WINDOW:
            return True, f"only {n_total} exits (need {_RECENT_EXIT_WINDOW} to judge)"
        n_stale = sum(1 for r in rows if r["exit_reason"] == "stale_forecast")
        rate = n_stale / n_total
        if rate > _STALE_EXIT_RATE_LIMIT:
            return False, (
                f"stale_forecast rate {rate:.0%} ({n_stale}/{n_total} recent exits) "
                f"exceeds {_STALE_EXIT_RATE_LIMIT:.0%} limit"
            )
        return True, f"stale_forecast rate {rate:.0%} ({n_stale}/{n_total})"
    except Exception as e:
        return False, f"DB error: {e}"


# ── Run all checks ────────────────────────────────────────────────────────────

def run_checks() -> dict[str, tuple[bool, str]]:
    return {
        "process_alive":     check_process_alive(),
        "log_activity":      check_log_activity(),
        "forecast_freshness": check_forecast_freshness(),
        "bankroll":          check_bankroll(),
        "stale_exit_rate":   check_stale_exit_rate(),
    }


def print_summary(results: dict[str, tuple[bool, str]]) -> None:
    print(f"\n{'─'*55}")
    print(f"  Paper Watchdog — {_ts()}")
    print(f"{'─'*55}")
    all_ok = True
    for name, (ok, detail) in results.items():
        icon = "✓" if ok else "✗"
        print(f"  {icon}  {name:<22}  {detail}")
        if not ok:
            all_ok = False
    print(f"{'─'*55}")
    print(f"  Overall: {'OK' if all_ok else 'DEGRADED — restart needed'}")
    print(f"{'─'*55}\n")


# ── Restart ───────────────────────────────────────────────────────────────────

def kill_existing() -> None:
    """Send SIGTERM to the current bot process if alive."""
    if not _PID_FILE.exists():
        return
    try:
        pid = int(_PID_FILE.read_text().strip())
        os.kill(pid, signal.SIGTERM)
        _wlog(f"[watchdog] Sent SIGTERM to pid={pid}")
        time.sleep(3)
    except (ValueError, OSError, ProcessLookupError):
        pass


def restart_paper_loop() -> None:
    """Kill existing process and start a fresh paper loop."""
    _wlog("[watchdog] Restarting paper loop...")
    kill_existing()
    log_path = _ROOT / "data" / f"overnight_{datetime.now(timezone.utc).strftime('%Y%m%d')}_watchdog.log"
    _wlog(f"[watchdog] Log → {log_path}")
    with open(log_path, "a") as log_f:
        proc = subprocess.Popen(
            _LOOP_CMD,
            stdout=log_f,
            stderr=log_f,
            cwd=str(_ROOT),
        )
    _wlog(f"[watchdog] Started paper loop pid={proc.pid}")
    # Write new PID
    _PID_FILE.write_text(str(proc.pid))


# ── Self-test ─────────────────────────────────────────────────────────────────

def run_self_test() -> bool:
    """Run a single paper cycle in dry_run mode to smoke-test the pipeline."""
    _wlog("[watchdog] Running self-test (single dry-run cycle)...")
    try:
        result = subprocess.run(
            [sys.executable, str(_ROOT / "main.py"), "--paper"],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(_ROOT),
        )
        if result.returncode == 0:
            _wlog("[watchdog] Self-test PASSED")
            return True
        else:
            _wlog(f"[watchdog] Self-test FAILED (exit={result.returncode})")
            _wlog(f"[watchdog] stderr: {result.stderr[-500:]}")
            return False
    except subprocess.TimeoutExpired:
        _wlog("[watchdog] Self-test TIMED OUT (>120s)")
        return False
    except Exception as e:
        _wlog(f"[watchdog] Self-test ERROR: {e}")
        return False


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Paper loop self-healing watchdog")
    parser.add_argument("--loop", action="store_true", help="Poll every 60s indefinitely")
    parser.add_argument("--self-test", action="store_true", dest="self_test",
                        help="Smoke-test the pipeline before starting")
    parser.add_argument("--interval", type=int, default=60,
                        help="Poll interval in seconds (default: 60)")
    args = parser.parse_args()

    _WATCHDOG_LOG.parent.mkdir(parents=True, exist_ok=True)

    if args.self_test:
        ok = run_self_test()
        sys.exit(0 if ok else 1)

    def _write_health_report() -> None:
        """Write health_report.json — non-critical, fully wrapped."""
        try:
            import sqlite3 as _sqlite3
            sys.path.insert(0, str(_ROOT))
            from state.db import init_db as _init_db
            from scripts.health_report import generate_health_report
            _conn = _init_db(_PAPER_DB)
            generate_health_report(_conn)
        except Exception as _exc:
            _wlog(f"[watchdog] health_report error (non-fatal): {_exc}")

    def _once() -> bool:
        """Run checks once. Return True if all OK."""
        results = run_checks()
        print_summary(results)
        _write_health_report()
        failed = [name for name, (ok, _) in results.items() if not ok]
        if not failed:
            return True
        for name in failed:
            _wlog(f"[watchdog] CHECK FAILED: {name} — {results[name][1]}")
        # Restart on process/forecast/log failures (not just stale_exit_rate alone)
        should_restart = any(
            name in failed for name in ("process_alive", "forecast_freshness", "log_activity")
        )
        if should_restart:
            restart_paper_loop()
        return False

    if args.loop:
        _wlog(f"[watchdog] Starting continuous watch (interval={args.interval}s)")
        while True:
            _once()
            time.sleep(args.interval)
    else:
        ok = _once()
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
