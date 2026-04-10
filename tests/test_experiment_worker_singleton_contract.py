from __future__ import annotations

from pathlib import Path


def test_experiment_worker_has_authoritative_pid_lock():
    src = Path("scripts/experiment_worker.py").read_text(encoding="utf-8")
    assert 'WORKER_PID_PATH = Path("data/experiment_worker.pid")' in src
    assert 'def _acquire_worker_lock():' in src
    assert 'fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)' in src
    assert '_worker_lock_fh = _acquire_worker_lock()' in src


def test_experiment_overnight_uses_pidfiles_and_cleans_stale_pidfile():
    src = Path("scripts/experiment_overnight.sh").read_text(encoding="utf-8")
    assert 'process_matches_script()' in src
    assert 'pgrep -fo "$WORKER_CMD"' not in src
    assert 'Removing stale experiment worker pidfile' in src
    assert 'echo "$NEW_WORKER_PID" > "$WORKER_PID_FILE"' in src or 'echo "$PAPER_PID" > "$BOT_PIDFILE"' in src
    assert 'WORKER_SCRIPT=' in src


def test_experiment_worker_cleans_its_pidfile_on_exit_contract():
    src = Path("scripts/experiment_worker.py").read_text(encoding="utf-8")
    assert 'def _cleanup_worker_pidfile() -> None:' in src
    assert 'if current == str(os.getpid()):' in src
    assert 'WORKER_PID_PATH.unlink()' in src
    assert 'atexit.register(_cleanup_worker_pidfile)' in src


def test_experiment_overnight_disables_worker_by_default_contract():
    src = Path("scripts/experiment_overnight.sh").read_text(encoding="utf-8")
    assert 'ENABLE_EXPERIMENT_WORKER="${ENABLE_EXPERIMENT_WORKER:-0}"' in src
    assert 'Experiment worker disabled (ENABLE_EXPERIMENT_WORKER=0)' in src


def test_experiment_morning_check_skips_worker_when_disabled_contract():
    src = Path("scripts/experiment_morning_check.py").read_text(encoding="utf-8")
    assert 'worker_enabled = os.environ.get("ENABLE_EXPERIMENT_WORKER", "0") == "1"' in src
    assert 'disabled by ENABLE_EXPERIMENT_WORKER=0' in src
