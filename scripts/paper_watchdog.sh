#!/bin/bash
# Launchd / cron watchdog for the paper loop.
# Authoritative process identity comes from data/bot.pid, which is owned by main.py
# via fcntl flock. data/paper.pid is only a launcher mirror for observability.
set -u
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MAIN_SCRIPT="$ROOT/main.py"
ENV_FILE="$ROOT/.env.dev"
BOT_PIDFILE="data/bot.pid"
LAUNCH_PIDFILE="data/paper.pid"
LOGFILE="data/paper_loop.log"
WDLOGFILE="data/reports/watchdog.log"
MAX_LOG_MB=50

cd "$ROOT"
mkdir -p "$(dirname "$WDLOGFILE")"

wdlog() {
    echo "$(date): $1" >> "$WDLOGFILE"
}

read_pidfile() {
    local f="$1"
    if [ -f "$f" ]; then
        cat "$f" 2>/dev/null | tr -d '[:space:]'
    fi
}

is_pid_alive() {
    local pid="${1:-}"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

process_matches_repo_main() {
    local pid="${1:-}"
    local cmd=""
    [ -n "$pid" ] || return 1
    cmd="$(ps -p "$pid" -o command= 2>/dev/null | tr -d '\n')"
    [ -n "$cmd" ] || return 1
    case "$cmd" in
        *"$MAIN_SCRIPT"*--paper*--loop*) return 0 ;;
        *) return 1 ;;
    esac
}

authoritative_pid() {
    local pid
    pid="$(read_pidfile "$BOT_PIDFILE")"
    if is_pid_alive "$pid" && process_matches_repo_main "$pid"; then
        echo "$pid"
        return 0
    fi
    [ -n "$pid" ] && rm -f "$BOT_PIDFILE"
    return 1
}

cycle_age_minutes() {
    sqlite3 data/paper_bot.db "SELECT CAST((julianday('now') - julianday(MAX(started_at))) * 24 * 60 AS INTEGER)
         FROM cycle_ledger WHERE started_at IS NOT NULL;" 2>/dev/null
}

poll_interval_seconds() {
    if [ -f "$ENV_FILE" ]; then
        awk -F= '/^POLL_INTERVAL_S=/{print $2; exit}' "$ENV_FILE" 2>/dev/null
    fi
}

stall_threshold_minutes() {
    local sec
    sec=$(poll_interval_seconds)
    case "$sec" in
        ''|*[!0-9]*) sec=900 ;;
    esac
    local poll_min
    poll_min=$(( (sec + 59) / 60 ))
    local threshold
    threshold=$(( poll_min * 2 + 5 ))
    if [ "$threshold" -lt 15 ]; then
        threshold=15
    fi
    echo "$threshold"
}

graceful_kill() {
    local pid="$1"
    if [ -z "$pid" ]; then return; fi
    local children
    children=$(pgrep -P "$pid" 2>/dev/null || true)
    kill -TERM "$pid" 2>/dev/null || true
    for c in $children; do kill -TERM "$c" 2>/dev/null || true; done
    local i=0
    while [ "$i" -lt 15 ]; do
        if ! kill -0 "$pid" 2>/dev/null; then return; fi
        sleep 2
        i=$((i + 1))
    done
    for c in $children; do kill -9 "$c" 2>/dev/null || true; done
    kill -9 "$pid" 2>/dev/null || true
}

wait_for_bot_pid() {
    local i pid
    for i in 1 2 3 4 5 6 7 8 9 10; do
        pid=""
        if pid="$(authoritative_pid)"; then
            [ -n "$pid" ] && { echo "$pid"; return 0; }
        fi
        sleep 1
    done
    return 1
}

wdlog "tick"

if [ -f "$LOGFILE" ]; then
    LOG_SIZE_MB=$(du -m "$LOGFILE" 2>/dev/null | cut -f1)
    if [ -n "$LOG_SIZE_MB" ] && [ "$LOG_SIZE_MB" -gt "$MAX_LOG_MB" ]; then
        TS=$(date +%Y%m%d_%H%M%S)
        if mv "$LOGFILE" "${LOGFILE}.${TS}" 2>/dev/null; then
            gzip "${LOGFILE}.${TS}" 2>/dev/null || true
            touch "$LOGFILE"
            ls -t "${LOGFILE}".*.gz 2>/dev/null | tail -n +6 | xargs rm -f 2>/dev/null || true
            echo "$(date): Rotated log (was ${LOG_SIZE_MB}MB)" >> "$LOGFILE"
            wdlog "rotated paper_loop.log (was ${LOG_SIZE_MB}MB)"
        fi
    fi
fi

AUTH_PID=""
if AUTH_PID="$(authoritative_pid)"; then
    AGE="$(cycle_age_minutes)"
    THRESHOLD="$(stall_threshold_minutes)"
    if [ -n "$AGE" ] && [ "$AGE" -gt "$THRESHOLD" ]; then
        echo "$(date): Cycle stalled ${AGE}min (> ${THRESHOLD}min), graceful restart of PID $AUTH_PID" >> "$LOGFILE"
        wdlog "cycle stalled ${AGE}min (> ${THRESHOLD}min), restarting PID $AUTH_PID"
        graceful_kill "$AUTH_PID"
        rm -f "$BOT_PIDFILE" "$LAUNCH_PIDFILE" data/loop.pid
    else
        exit 0
    fi
else
    rm -f "$LAUNCH_PIDFILE" data/loop.pid
fi

echo "$(date): Starting paper loop" >> "$LOGFILE"
wdlog "starting paper loop"
if [ ! -f "$ENV_FILE" ]; then
    echo "$(date): Missing repo-local env file $ENV_FILE; refusing to start" >> "$LOGFILE"
    wdlog "missing repo-local env file $ENV_FILE; refusing to start"
    exit 1
fi
if command -v caffeinate >/dev/null 2>&1; then
    nohup env WEATHER_BOT_ENV_FILE="$ENV_FILE" caffeinate -ims python3 -u "$MAIN_SCRIPT" --paper --loop >> "$LOGFILE" 2>&1 &
else
    nohup env WEATHER_BOT_ENV_FILE="$ENV_FILE" python3 -u "$MAIN_SCRIPT" --paper --loop >> "$LOGFILE" 2>&1 &
fi
LAUNCH_PID=$!
echo "$LAUNCH_PID" > "$LAUNCH_PIDFILE"

REAL_PID=""
if REAL_PID="$(wait_for_bot_pid)"; then
    echo "$(date): Started launcher PID $LAUNCH_PID, bot PID $REAL_PID" >> "$LOGFILE"
    wdlog "started launcher pid=$LAUNCH_PID bot pid=$REAL_PID"
else
    echo "$(date): Started launcher PID $LAUNCH_PID, bot.pid not observed yet" >> "$LOGFILE"
    wdlog "started launcher pid=$LAUNCH_PID (bot.pid pending)"
fi
