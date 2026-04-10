#!/usr/bin/env python3
"""
Self-healing watchdog for the trading bot.

Monitors the paper/live loop and:
- Auto-restarts if the process dies
- Detects stuck cycles (no progress for 15 minutes)
- Limits restart rate (max 5 per hour to prevent crash loops)
- Logs all restart events for diagnosis

Usage:
    python3 scripts/watchdog.py --paper   # watch paper loop
    python3 scripts/watchdog.py --live    # watch live loop
"""
import os, sys, time, json, subprocess
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
MAIN_SCRIPT = ROOT / "main.py"
BOT_PID_PATH = DATA_DIR / "bot.pid"
LOOP_PID_PATH = DATA_DIR / "loop.pid"

MAX_RESTARTS_PER_HOUR = 5
STUCK_TIMEOUT_SECONDS = 900  # 15 minutes without a cycle = stuck
HEALTH_FILE = DATA_DIR / "health.json"
RESTART_LOG = DATA_DIR / "restart_log.json"


def read_health():
    try:
        return json.loads(Path(HEALTH_FILE).read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def is_stuck(health):
    if not health or "last_cycle_at" not in health:
        return False
    try:
        last = datetime.fromisoformat(health["last_cycle_at"])
        return (datetime.now(last.tzinfo) - last).total_seconds() > STUCK_TIMEOUT_SECONDS
    except Exception:
        return False


def log_restart(reason):
    log_path = Path(RESTART_LOG)
    entries = []
    if log_path.exists():
        try:
            entries = json.loads(log_path.read_text())
        except Exception:
            pass
    entries.append({"timestamp": datetime.now().isoformat(), "reason": reason})
    log_path.write_text(json.dumps(entries[-100:], indent=2))


def recent_restart_count():
    try:
        entries = json.loads(Path(RESTART_LOG).read_text())
    except Exception:
        return 0
    cutoff = datetime.now() - timedelta(hours=1)
    return sum(
        1 for e in entries
        if datetime.fromisoformat(e["timestamp"]) > cutoff
    )


def start_loop(mode):
    BOT_PID_PATH.unlink(missing_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_file = DATA_DIR / f"overnight_{datetime.now().strftime('%Y%m%d_%H%M')}.log"
    proc = subprocess.Popen(
        ["python3", "-u", str(MAIN_SCRIPT), f"--{mode}", "--loop"],
        cwd=str(ROOT),
        stdout=open(log_file, "a"),
        stderr=subprocess.STDOUT,
    )
    LOOP_PID_PATH.write_text(str(proc.pid))
    print(f"[watchdog] Started loop PID {proc.pid} → {log_file}", flush=True)
    return proc


def main():
    mode = "paper" if "--paper" in sys.argv else "live"
    print(f"[watchdog] Monitoring {mode} loop. Max {MAX_RESTARTS_PER_HOUR} restarts/hour.", flush=True)

    proc = start_loop(mode)

    while True:
        time.sleep(30)  # check every 30 seconds

        # Check if process died
        if proc.poll() is not None:
            if recent_restart_count() >= MAX_RESTARTS_PER_HOUR:
                print("[watchdog] CIRCUIT BREAKER: too many restarts. Stopping.", flush=True)
                sys.exit(1)
            reason = f"process died with exit code {proc.returncode}"
            print(f"[watchdog] {reason}. Restarting...", flush=True)
            log_restart(reason)
            proc = start_loop(mode)
            continue

        # Check if stuck
        health = read_health()
        if is_stuck(health):
            reason = "stuck: no cycle completed in 15 minutes"
            print(f"[watchdog] {reason}. Killing and restarting...", flush=True)
            log_restart(reason)
            proc.kill()
            proc.wait()
            proc = start_loop(mode)


if __name__ == "__main__":
    main()
