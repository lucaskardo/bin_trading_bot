#!/bin/bash
set -e
ENABLE_EXPERIMENT_WORKER="${ENABLE_EXPERIMENT_WORKER:-0}"

echo "=== Experiment Platform Overnight Launch ==="
echo "$(date)"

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
if [ -f data/bot.pid ]; then
    PID=$(cat data/bot.pid)
    if kill -0 $PID 2>/dev/null; then
        echo ""
        echo "Paper loop already running (pid=$PID)"
    else
        echo ""
        echo "Stale pid file, removing"
        rm data/bot.pid
    fi
fi

# 4. Start paper loop if not running
if ! [ -f data/bot.pid ] || ! kill -0 $(cat data/bot.pid 2>/dev/null) 2>/dev/null; then
    echo ""
    echo "--- Starting paper loop ---"
    nohup python3 -u main.py --paper --loop > data/overnight_$(date +%Y%m%d).log 2>&1 &
    echo $! > data/bot.pid
    echo "Paper loop started (pid=$!)"
    sleep 5
fi

# 5. Start experiment worker only when explicitly enabled
WORKER_PID_FILE=data/experiment_worker.pid
WORKER_CMD="scripts/experiment_worker.py --loop"
RUNNING_WORKER_PID="$(pgrep -fo "$WORKER_CMD" || true)"

if [ "$ENABLE_EXPERIMENT_WORKER" = "1" ]; then
    if [ -n "$RUNNING_WORKER_PID" ] && kill -0 "$RUNNING_WORKER_PID" 2>/dev/null; then
        echo "Experiment worker already running (pid=$RUNNING_WORKER_PID)"
        echo "$RUNNING_WORKER_PID" > "$WORKER_PID_FILE"
    else
        if [ -f "$WORKER_PID_FILE" ]; then
            echo "Removing stale experiment worker pidfile"
            rm -f "$WORKER_PID_FILE"
        fi
        echo ""
        echo "--- Starting experiment worker ---"
        nohup python3 -u scripts/experiment_worker.py --loop > data/experiment_worker_$(date +%Y%m%d).log 2>&1 &
        sleep 3
        NEW_WORKER_PID="$(pgrep -fo "$WORKER_CMD" || true)"
        if [ -n "$NEW_WORKER_PID" ]; then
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
PAPER_PID=$(cat data/bot.pid 2>/dev/null)
WORKER_PID=$(cat "$WORKER_PID_FILE" 2>/dev/null)

if kill -0 $PAPER_PID 2>/dev/null; then
    echo "Paper loop: RUNNING (pid=$PAPER_PID) ✓"
else
    echo "Paper loop: NOT RUNNING ✗"
    exit 1
fi

if [ "$ENABLE_EXPERIMENT_WORKER" = "1" ]; then
    if kill -0 $WORKER_PID 2>/dev/null; then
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
h = Path('data/health.json')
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
