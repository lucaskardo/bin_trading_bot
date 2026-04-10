#!/usr/bin/env python3
"""
Chaos tests: deliberately inject failures to verify resilience.

Usage:
    python3 scripts/chaos_test.py
"""
import os, sys, subprocess, json
from pathlib import Path


def run(label, fn):
    print(f"TEST: {label}...", end=" ", flush=True)
    try:
        fn()
    except Exception as e:
        print(f"ERROR — {e}")


def test_stale_lockfile():
    Path("data/bot.pid").write_text("99999")
    result = subprocess.run(
        ["python3", "-c",
         "import sys; sys.path.insert(0, '.'); from main import _acquire_pid_lock; _acquire_pid_lock(); print('OK')"],
        capture_output=True, text=True, timeout=10
    )
    Path("data/bot.pid").unlink(missing_ok=True)
    if "OK" in result.stdout:
        print("PASS")
    else:
        print(f"FAIL — {result.stderr[:200]}")


def test_corrupt_health():
    Path("data/health.json").write_text("{bad json!!}")
    result = subprocess.run(
        ["python3", "main.py", "--health"],
        capture_output=True, text=True, timeout=10
    )
    if result.returncode == 0:
        print("PASS")
    else:
        print(f"FAIL — {result.stderr[:200]}")


def test_empty_lockfile():
    Path("data/bot.pid").write_text("")
    result = subprocess.run(
        ["python3", "-c",
         "import sys; sys.path.insert(0, '.'); from main import _acquire_pid_lock; _acquire_pid_lock(); print('OK')"],
        capture_output=True, text=True, timeout=10
    )
    Path("data/bot.pid").unlink(missing_ok=True)
    if "OK" in result.stdout:
        print("PASS")
    else:
        print(f"FAIL — {result.stderr[:200]}")


if __name__ == "__main__":
    print("=== CHAOS TESTS ===")
    os.system("rm -f data/bot.pid")
    run("stale lockfile (dead PID)", test_stale_lockfile)
    run("corrupt health.json", test_corrupt_health)
    run("empty lockfile", test_empty_lockfile)
    print("\nDone.")
