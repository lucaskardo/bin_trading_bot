#!/bin/bash
# bot_status.sh — comprehensive paper bot diagnostic
set -u
DB="data/paper_bot.db"
LOG="data/paper_loop.log"
WD_LOG="data/reports/watchdog.log"

bar() { printf '%.0s━' {1..72}; echo; }
hdr() { echo; bar; echo "  $1"; bar; }

cd "$(dirname "$0")" 2>/dev/null || true

hdr "1. PROCESS & WRAPPER"
PID=$(cat data/paper.pid 2>/dev/null)
echo "PID file: $PID"
if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
    echo "Status: ALIVE"
    ps -p "$PID" -o pid,ppid,etime,pcpu,pmem,rss,command 2>/dev/null
    echo
    echo "Children of $PID:"
    pgrep -P "$PID" 2>/dev/null | while read c; do
        ps -p "$c" -o pid,ppid,etime,command 2>/dev/null
    done
    echo
    echo "All caffeinate processes on system:"
    pgrep -lf caffeinate 2>/dev/null || echo "  (none)"
    echo
    echo "Power assertions (App Nap proof):"
    pmset -g assertions 2>/dev/null | grep -E "pid $PID|PreventUserIdle|PreventSystemSleep" || echo "  (no assertions found for this PID)"
else
    echo "Status: DEAD or PID unknown"
fi

hdr "2. CYCLE CADENCE"
sqlite3 "$DB" <<'SQL'
.headers on
.mode column
SELECT COUNT(*) AS total_cycles,
       MIN(started_at) AS earliest,
       MAX(started_at) AS latest,
       CAST((julianday('now') - julianday(MAX(started_at))) * 24 * 60 AS INTEGER) AS minutes_since_last
FROM cycle_ledger;
SELECT '';
SELECT 'last_hour'  AS window, COUNT(*) AS cycles FROM cycle_ledger WHERE julianday(started_at) > julianday('now','-1 hour')
UNION ALL SELECT 'last_3h',  COUNT(*) FROM cycle_ledger WHERE julianday(started_at) > julianday('now','-3 hours')
UNION ALL SELECT 'last_6h',  COUNT(*) FROM cycle_ledger WHERE julianday(started_at) > julianday('now','-6 hours')
UNION ALL SELECT 'last_12h', COUNT(*) FROM cycle_ledger WHERE julianday(started_at) > julianday('now','-12 hours')
UNION ALL SELECT 'last_24h', COUNT(*) FROM cycle_ledger WHERE julianday(started_at) > julianday('now','-24 hours');
SELECT '';
SELECT 'Open cycles (potentially stuck):' AS note;
SELECT cycle_number, started_at, status FROM cycle_ledger WHERE status='open' ORDER BY started_at DESC LIMIT 5;
SQL

hdr "3. POSITIONS & SETTLEMENTS"
sqlite3 "$DB" <<'SQL'
.headers on
.mode column
SELECT status, COUNT(*) AS n, ROUND(SUM(COALESCE(size_usd,0)),2) AS total_size_usd
FROM positions GROUP BY status ORDER BY n DESC;
SELECT '';
SELECT 'WON/LOST settlements (the big question):' AS note;
SELECT COUNT(*) AS settled_count,
       SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END) AS won,
       SUM(CASE WHEN status='LOST' THEN 1 ELSE 0 END) AS lost,
       ROUND(SUM(realized_pnl),2) AS net_pnl
FROM positions WHERE status IN ('WON','LOST');
SELECT '';
SELECT 'Recent exits (last 3 hours):' AS note;
SELECT exit_reason, COUNT(*) AS n, ROUND(SUM(realized_pnl),2) AS pnl
FROM positions
WHERE julianday(closed_at) > julianday('now','-3 hours') AND exit_reason IS NOT NULL
GROUP BY exit_reason ORDER BY n DESC;
SQL

hdr "4. PORTFOLIO & ACCOUNTING"
sqlite3 "$DB" <<'SQL'
.headers on
.mode column
SELECT bankroll, cash_available, total_pnl FROM portfolio WHERE id=1;
SELECT '';
SELECT 'Open exposure:' AS note;
SELECT COUNT(*) AS open_n, ROUND(SUM(size_usd),2) AS open_size_usd
FROM positions WHERE status NOT IN ('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT');
SQL

hdr "5. STRATEGY & SIDECAR HEARTBEATS (last 30 min)"
sqlite3 "$DB" <<'SQL'
.headers on
.mode column
SELECT component,
       SUM(CASE WHEN status='ran' THEN 1 ELSE 0 END) AS ran,
       SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
       SUM(CASE WHEN status LIKE 'skipped%' THEN 1 ELSE 0 END) AS skipped,
       MAX(detail) AS last_detail
FROM component_health
WHERE julianday(ts) > julianday('now','-30 minutes')
GROUP BY component
ORDER BY component;
SQL

hdr "6. SIGNAL FUNNEL (last 6 hours)"
sqlite3 "$DB" <<'SQL'
.headers on
.mode column
-- Shadow signals are rejected by design; exclude from denominator so rate
-- reflects real filter decisions (matches full_health_check.py semantics).
SELECT
    COUNT(*) AS total_signals,
    SUM(CASE WHEN rejection_reason = 'shadow' THEN 1 ELSE 0 END) AS shadow,
    SUM(CASE WHEN rejection_reason IS NULL THEN 1 ELSE 0 END) AS accepted,
    COUNT(*) - SUM(CASE WHEN rejection_reason = 'shadow' THEN 1 ELSE 0 END) AS non_shadow_total,
    ROUND(100.0 * SUM(CASE WHEN rejection_reason IS NULL THEN 1 ELSE 0 END)
        / NULLIF(COUNT(*) - SUM(CASE WHEN rejection_reason = 'shadow' THEN 1 ELSE 0 END), 0), 1)
        AS non_shadow_acceptance_pct
FROM signal_log WHERE julianday(timestamp) > julianday('now','-6 hours');
SELECT '';
SELECT 'Top rejection reasons:' AS note;
SELECT rejection_reason, COUNT(*) AS n
FROM signal_log
WHERE rejection_reason IS NOT NULL AND julianday(timestamp) > julianday('now','-6 hours')
GROUP BY rejection_reason ORDER BY n DESC LIMIT 15;
SELECT '';
SELECT 'Acceptance by strategy (last 6h):' AS note;
SELECT strategy_name,
       COUNT(*) AS total,
       SUM(CASE WHEN rejection_reason = 'shadow' THEN 1 ELSE 0 END) AS shadow,
       SUM(CASE WHEN rejection_reason IS NULL THEN 1 ELSE 0 END) AS accepted,
       ROUND(100.0 * SUM(CASE WHEN rejection_reason IS NULL THEN 1 ELSE 0 END)
           / NULLIF(COUNT(*) - SUM(CASE WHEN rejection_reason = 'shadow' THEN 1 ELSE 0 END), 0), 1)
           AS non_shadow_pct
FROM signal_log WHERE julianday(timestamp) > julianday('now','-6 hours')
GROUP BY strategy_name ORDER BY total DESC;
SQL

hdr "7. FORECAST COVERAGE"
sqlite3 "$DB" <<'SQL'
.headers on
.mode column
SELECT model_name, COUNT(*) AS rows,
       MIN(target_date) AS earliest_target,
       MAX(target_date) AS latest_target,
       ROUND((julianday('now') - julianday(MAX(fetched_at))) * 24 * 60, 1) AS minutes_since_newest_fetch
FROM forecasts GROUP BY model_name ORDER BY rows DESC;
SELECT '';
SELECT 'Coverage by city (top 10):' AS note;
SELECT city, COUNT(DISTINCT target_date) AS dates, COUNT(DISTINCT model_name) AS models
FROM forecasts GROUP BY city ORDER BY dates DESC LIMIT 10;
SQL

hdr "8. WATCHDOG ACTIVITY"
echo "Cron entry:"
crontab -l 2>/dev/null | grep paper_watchdog || echo "  (none)"
echo
if [ -f "$WD_LOG" ]; then
    echo "Watchdog log size: $(du -h "$WD_LOG" | cut -f1)"
    echo "Last 10 watchdog ticks:"
    tail -10 "$WD_LOG"
    echo
    echo "Restart events overnight:"
    echo -n "  starts: "; grep -c "starting paper loop" "$WD_LOG" 2>/dev/null || echo 0
    echo -n "  stalls: "; grep -c "cycle stalled" "$WD_LOG" 2>/dev/null || echo 0
    echo -n "  rotations: "; grep -c "rotated" "$WD_LOG" 2>/dev/null || echo 0
else
    echo "No watchdog log yet"
fi

hdr "9. LOG STATE"
ls -lh data/paper_loop.log* 2>/dev/null | head
echo
echo "Errors / exceptions in last 1000 lines:"
tail -1000 "$LOG" 2>/dev/null | grep -ciE "error|exception|traceback|fatal" || echo "  0"

hdr "10. DISK & DB SIZE"
df -h "$(pwd)" | tail -1
echo
ls -lh data/paper_bot.db data/paper_bot.db-wal data/paper_bot.db-shm 2>/dev/null

hdr "11. RECENT LEARNING ACTIVITY"
sqlite3 "$DB" <<'SQL'
.headers on
.mode column
SELECT 'param_versions count:' AS note;
SELECT COUNT(*) AS total FROM param_versions;
SELECT '';
SELECT 'forecast_residuals:' AS note;
SELECT lead_bucket, source_env, COUNT(*) FROM forecast_residuals GROUP BY lead_bucket, source_env;
SQL

hdr "12. GIT STATE"
git log --oneline -10
echo
git status -s
echo
echo "Unpushed commits:"
git log --oneline @{u}.. 2>/dev/null || echo "  (up to date)"

hdr "13. HEALTH SCRIPTS"
echo "--- daily_paper_check ---"
python3 scripts/daily_paper_check.py 2>&1 | tail -25
echo "exit: $?"
echo
echo "--- validate_settlements ---"
python3 scripts/validate_settlements.py 2>&1 | tail -15
echo "exit: $?"

hdr "DONE"
echo "Generated: $(date)"
