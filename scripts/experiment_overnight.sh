#!/bin/bash
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MAIN_SCRIPT="$ROOT/main.py"
WORKER_SCRIPT="$ROOT/scripts/experiment_worker.py"
ENV_FILE="$ROOT/.env.dev"
BOT_PIDFILE="$ROOT/data/bot.pid"
WORKER_PID_FILE="$ROOT/data/experiment_worker.pid"
HEALTH_FILE="$ROOT/data/health.json"

cd "$ROOT"

env_file_value() {
    local key="$1"
    local default_value="${2:-}"
    local value=""
    if [ -f "$ENV_FILE" ]; then
        value="$(awk -F= -v k="$key" '$1 == k {print $2; exit}' "$ENV_FILE" 2>/dev/null)"
    fi
    if [ -n "$value" ]; then
        echo "$value"
    else
        echo "$default_value"
    fi
}

ENABLE_EXPERIMENT_WORKER="$(env_file_value ENABLE_EXPERIMENT_WORKER 0)"

process_matches_script() {
    local pid="${1:-}"
    local script_path="${2:-}"
    local cmd=""
    [ -n "$pid" ] || return 1
    [ -n "$script_path" ] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    cmd="$(ps -p "$pid" -o command= 2>/dev/null | tr -d '\n')"
    [ -n "$cmd" ] || return 1
    case "$cmd" in
        *"$script_path"*) return 0 ;;
        *) return 1 ;;
    esac
}

echo "=== Experiment Platform Overnight Launch ==="
echo "$(date)"

if [ ! -f "$ENV_FILE" ]; then
    echo "Missing repo-local env file: $ENV_FILE"
    exit 1
fi

# 1. Run all tests first
echo ""
echo "--- Running full test suite ---"
python3 -m pytest tests/ -q --ignore=tests/test_ensemble_segments.py
if [ $? -ne 0 ]; then
    echo "TESTS FAILED — aborting overnight launch"
    exit 1
fi
echo "All tests passed ✓"

# 2. Run experiment-specific tests
echo ""
echo "--- Running experiment tests ---"
python3 -m pytest tests/test_experiment*.py -v
echo "Experiment tests passed ✓"

# 3. Check if paper loop is already running
if [ -f "$BOT_PIDFILE" ]; then
    PID=$(cat "$BOT_PIDFILE")
    if process_matches_script "$PID" "$MAIN_SCRIPT"; then
        echo ""
        echo "Paper loop already running (pid=$PID)"
    else
        echo ""
        echo "Stale pid file, removing"
        rm -f "$BOT_PIDFILE"
    fi
fi

# 4. Start paper loop if not running
if ! [ -f "$BOT_PIDFILE" ] || ! process_matches_script "$(cat "$BOT_PIDFILE" 2>/dev/null)" "$MAIN_SCRIPT"; then
    echo ""
    echo "--- Starting paper loop ---"
    nohup env WEATHER_BOT_ENV_FILE="$ENV_FILE" python3 -u "$MAIN_SCRIPT" --paper --loop > "$ROOT/data/overnight_$(date +%Y%m%d).log" 2>&1 &
    echo $! > "$BOT_PIDFILE"
    echo "Paper loop started (pid=$!)"
    sleep 5
fi

# 5. Start experiment worker only when explicitly enabled
if [ "$ENABLE_EXPERIMENT_WORKER" = "1" ]; then
    RUNNING_WORKER_PID="$(cat "$WORKER_PID_FILE" 2>/dev/null || true)"
    if process_matches_script "$RUNNING_WORKER_PID" "$WORKER_SCRIPT"; then
        echo "Experiment worker already running (pid=$RUNNING_WORKER_PID)"
        echo "$RUNNING_WORKER_PID" > "$WORKER_PID_FILE"
    else
        if [ -f "$WORKER_PID_FILE" ]; then
            echo "Removing stale experiment worker pidfile"
            rm -f "$WORKER_PID_FILE"
        fi
        echo ""
        echo "--- Starting experiment worker ---"
        nohup env WEATHER_BOT_ENV_FILE="$ENV_FILE" python3 -u "$WORKER_SCRIPT" --loop > "$ROOT/data/experiment_worker_$(date +%Y%m%d).log" 2>&1 &
        sleep 3
        NEW_WORKER_PID="$(cat "$WORKER_PID_FILE" 2>/dev/null || true)"
        if process_matches_script "$NEW_WORKER_PID" "$WORKER_SCRIPT"; then
            echo "$NEW_WORKER_PID" > "$WORKER_PID_FILE"
            echo "Experiment worker started (pid=$NEW_WORKER_PID)"
        else
            echo "Experiment worker failed to start"
            exit 1
        fi
    fi
else
    if [ -f "$WORKER_PID_FILE" ]; then
        OLD_WORKER_PID="$(cat "$WORKER_PID_FILE" 2>/dev/null || true)"
        if [ -z "$OLD_WORKER_PID" ] || ! kill -0 "$OLD_WORKER_PID" 2>/dev/null; then
            echo "Removing stale experiment worker pidfile"
            rm -f "$WORKER_PID_FILE"
        fi
    fi
    echo "Experiment worker disabled (ENABLE_EXPERIMENT_WORKER=0)"
fi

# 6. Verify both are running
echo ""
echo "--- Verifying processes ---"
PAPER_PID=$(cat "$BOT_PIDFILE" 2>/dev/null)
WORKER_PID=$(cat "$WORKER_PID_FILE" 2>/dev/null)

if process_matches_script "$PAPER_PID" "$MAIN_SCRIPT"; then
    echo "Paper loop: RUNNING (pid=$PAPER_PID) ✓"
else
    echo "Paper loop: NOT RUNNING ✗"
    exit 1
fi

if [ "$ENABLE_EXPERIMENT_WORKER" = "1" ]; then
    if process_matches_script "$WORKER_PID" "$WORKER_SCRIPT"; then
        echo "Experiment worker: RUNNING (pid=$WORKER_PID) ✓"
    else
        echo "Experiment worker: NOT RUNNING ✗"
        exit 1
    fi
else
    echo "Experiment worker: SKIPPED (ENABLE_EXPERIMENT_WORKER=0)"
fi

# 7. Run diagnostic
echo ""
echo "--- Experiment diagnostic ---"
python3 scripts/experiment_diagnostic.py || true

# 8. Initial health check (wait for first cycle)
echo ""
echo "--- Waiting 30s for first cycle ---"
sleep 30
python3 -c "
import json
from pathlib import Path
h = Path('$HEALTH_FILE')
if h.exists():
    d = json.loads(h.read_text())
    print(f'Health: {d.get(\"status\", \"unknown\")}')
    print(f'Cycle: {d.get(\"cycle_number\", \"?\")}')
    print(f'Bankroll: \${d.get(\"bankroll\", 0):.2f}')
else:
    print('No health.json yet — first cycle may not have completed')
"

echo ""
echo "=== Overnight launch complete ==="
echo "Check in the morning with: python3 scripts/experiment_morning_check.py"
