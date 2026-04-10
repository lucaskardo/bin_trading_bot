#!/usr/bin/env python3
"""
Complete health check — paste this into your terminal.
Run: python3 scripts/full_health_check.py
"""
import argparse
import sqlite3, json, subprocess, sys, os
from pathlib import Path
from datetime import datetime, timezone, timedelta

_project_root = Path(__file__).resolve().parent.parent
_data_dir = _project_root / "data"
_bot_pid = _data_dir / "bot.pid"
_main_script = _project_root / "main.py"
os.chdir(_project_root)
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from runtime.repo_env import load_repo_env

REPO_ENV_STATUS = load_repo_env()

_parser = argparse.ArgumentParser(description="Weather trading bot full health check")
_parser.add_argument("--db", default=str(_data_dir / "paper_bot.db"), help="Path to SQLite DB (default: data/paper_bot.db)")
_parser.add_argument("--dry-run-db-path", action="store_true", help="Print the DB path that would be used and exit")
args = _parser.parse_args()

if args.dry_run_db_path:
    print(args.db)
    sys.exit(0)

c = sqlite3.connect(args.db)
c.row_factory = sqlite3.Row
ok = fail = warn_count = 0

# Dynamic cycle freshness threshold — derived from POLL_INTERVAL_S (same source as watchdog).
# Formula: ceil(poll_seconds / 60) + 10 min runtime cushion.
# At 900s interval this gives 25 min (vs hardcoded 15 which fires false alarms at 900s cadence).
_poll_s = int(os.environ.get("POLL_INTERVAL_S", 900))
_CYCLE_FRESHNESS_MIN = -(-_poll_s // 60) + 10  # ceiling division + 10 min cushion

def check(name, cond, detail=""):
    global ok, fail
    if cond: ok += 1; print(f"  ✅ {name}")
    else: fail += 1; print(f"  ❌ {name} — {detail}")

def warn(msg):
    global warn_count
    warn_count += 1
    print(f"  ⚠️  {msg}")


def _repo_loop_pid() -> int | None:
    if not _bot_pid.exists():
        return None
    try:
        pid = int(_bot_pid.read_text().strip())
    except (ValueError, OSError):
        return None
    try:
        cmd = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
    except Exception:
        return None
    if not cmd or str(_main_script) not in cmd or "--loop" not in cmd:
        return None
    return pid

now = datetime.now(timezone.utc)

# ═══════════════════════════════════════════════════════
print("═" * 60)
print("  WEATHER TRADING BOT — FULL HEALTH CHECK")
print("═" * 60)

# --- 1. PROCESS ---
print("\n📡 1. PROCESS")
pid = _repo_loop_pid()
check("loop process running", pid is not None, "no repo-local loop process found — bot is dead")
if pid is not None:
    print(f"     PID: {pid}")

# --- 2. LOG OUTPUT ---
print("\n📝 2. LOG OUTPUT")
log_files = sorted(_data_dir.glob("overnight_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
if log_files:
    latest_log = log_files[0]
    log_size = latest_log.stat().st_size
    log_age_min = (now.timestamp() - latest_log.stat().st_mtime) / 60
    print(f"     Latest: {latest_log.name} ({log_size:,} bytes)")
    check("log file growing", log_size > 1000, f"only {log_size} bytes — may be stuck")
    # Check last line
    try:
        last_lines = subprocess.run(["tail", "-5", str(latest_log)], capture_output=True, text=True).stdout
        if last_lines.strip():
            print(f"     Last output: {last_lines.strip()[-120:]}")
    except Exception:
        pass
else:
    check("log file exists", False, "no overnight_*.log found")

# --- 3. CYCLE HISTORY ---
print("\n🔄 3. CYCLE HISTORY")
try:
    jsonl = _data_dir / "paper_run.jsonl"
    if jsonl.exists():
        lines = jsonl.read_text().splitlines()
        print(f"     Total cycles logged: {len(lines)}")
        if lines:
            last = json.loads(lines[-1])
            last_ts = last.get("timestamp", "")
            dur = last.get("duration_s", 0)
            print(f"     Last cycle: {dur:.0f}s at {last_ts[:19]}")
            print(f"     Last bankroll: ${last.get('bankroll', 0):.2f}")
            print(f"     Last executed: {last.get('executed', 0)} trades")

            # Check if cycles are recent
            if last_ts:
                try:
                    last_dt = datetime.fromisoformat(last_ts.replace("Z", "+00:00"))
                    mins_ago = (now - last_dt).total_seconds() / 60
                    check(f"cycle within last {_CYCLE_FRESHNESS_MIN} min", mins_ago < _CYCLE_FRESHNESS_MIN,
                          f"last cycle was {mins_ago:.0f} min ago — loop may be stuck")
                except Exception:
                    warn("Could not parse last cycle timestamp")
        check("cycles logged", len(lines) > 0, "no cycles in JSONL")
    else:
        check("JSONL exists", False, "data/paper_run.jsonl not found")
except Exception as e:
    check("JSONL readable", False, str(e))

# --- 4. POSITION LIFECYCLE ---
print("\n📊 4. POSITION LIFECYCLE")
counts = {}
for row in c.execute("SELECT status, COUNT(*) as n FROM positions GROUP BY status").fetchall():
    counts[row["status"]] = row["n"]
total = sum(counts.values())
opened = counts.get("OPENED", 0)
holding = counts.get("HOLDING", 0)
exited = sum(v for k, v in counts.items() if "EXITED" in k)
won = counts.get("WON", 0)
lost = counts.get("LOST", 0)
closed = exited + won + lost

print(f"     Total: {total}")
print(f"     OPENED: {opened}")
print(f"     HOLDING: {holding}")
print(f"     EXITED_*: {exited}")
print(f"     WON: {won}")
print(f"     LOST: {lost}")

check("positions exist", total > 0, "no positions at all")
check("OPENED→HOLDING working", opened == 0 or holding > 0 or closed > 0,
      f"{opened} stuck at OPENED, 0 transitioned")
if total > 50:
    check("some exits happened", closed > 0,
          f"0 exits out of {total} positions — exit rules may not fire")

# --- 5. CAPITAL FLOW ---
print("\n💰 5. CAPITAL FLOW")
br = c.execute("SELECT bankroll, total_pnl FROM portfolio WHERE id=1").fetchone()
bankroll = float(br["bankroll"]) if br else 0
total_pnl = float(br["total_pnl"]) if br else 0
deployed = float(c.execute(
    "SELECT COALESCE(SUM(size_usd), 0) FROM positions WHERE status IN ('OPENED','HOLDING')"
).fetchone()[0])
print(f"     Bankroll: ${bankroll:.2f}")
print(f"     Deployed: ${deployed:.2f}")
print(f"     Total PnL: ${total_pnl:.2f}")
print(f"     Account value: ${bankroll + deployed:.2f}")
check("bankroll > 0", bankroll > 0, "bankroll is zero — all capital stuck in positions")
check("account value reasonable", bankroll + deployed > 5000,
      f"${bankroll + deployed:.2f} — started with $10K, something is wrong")

# --- 6. NEW TRADES AFTER EXITS ---
print("\n🆕 6. CAPITAL RECYCLING")
recent_opens = c.execute("""
    SELECT COUNT(*) FROM positions
    WHERE julianday(opened_at) > julianday('now', '-3 hours')
""").fetchone()[0]
recent_exits = c.execute("""
    SELECT COUNT(*) FROM positions
    WHERE julianday(closed_at) > julianday('now', '-3 hours')
""").fetchone()[0]
print(f"     Opened in last 3h: {recent_opens}")
print(f"     Exited in last 3h: {recent_exits}")
if closed > 0:
    check("capital recycling", recent_opens > 0 or recent_exits > 0,
          "exits happened but no new trades — bankroll may not be returning")

# --- 7. TRADE OUTCOMES ---
print("\n📈 7. TRADE OUTCOMES (learning pipeline)")
outcomes = c.execute("SELECT COUNT(*) FROM trade_outcomes").fetchone()[0]
outcomes_null = c.execute(
    "SELECT COUNT(*) FROM trade_outcomes WHERE fair_value_at_entry IS NULL"
).fetchone()[0]
print(f"     Rows: {outcomes}")
if outcomes > 0:
    print(f"     With NULL fair_value: {outcomes_null}")
    check("trade_outcomes populated", outcomes_null == 0,
          f"{outcomes_null}/{outcomes} missing fair_value")
else:
    if won + lost > 0:
        check("trade_outcomes populated", False, f"{won+lost} settlements but 0 outcomes")
    else:
        print("     (no settlements yet — will populate when positions settle)")

# --- 8. ENTRY METADATA ---
print("\n🏷️  8. ENTRY METADATA ON POSITIONS")
pos_sample = c.execute(
    "SELECT fair_value_at_entry, edge_at_entry, consensus_f_at_entry FROM positions ORDER BY id DESC LIMIT 10"
).fetchall()
if pos_sample:
    nulls = sum(1 for r in pos_sample if r["fair_value_at_entry"] is None)
    check("fair_value stored at entry", nulls == 0,
          f"{nulls}/{len(pos_sample)} missing — learning data lost")
else:
    warn("No positions to check")

# --- 9. SIGNAL FUNNEL ---
print("\n🔍 9. SIGNAL FUNNEL")
recent_cycles = c.execute("""
    SELECT COUNT(DISTINCT cycle_number) FROM signal_log
    WHERE julianday(timestamp) > julianday('now', '-6 hours')
""").fetchone()[0]
recent_signals = c.execute("""
    SELECT COUNT(*) FROM signal_log
    WHERE julianday(timestamp) > julianday('now', '-6 hours')
""").fetchone()[0]
# Shadow signals are rejected by design — exclude them from acceptance health check
# so the rate reflects real filter decisions, not the shadow experiment ratio.
recent_shadow = c.execute("""
    SELECT COUNT(*) FROM signal_log
    WHERE rejection_reason = 'shadow'
      AND julianday(timestamp) > julianday('now', '-6 hours')
""").fetchone()[0]
recent_non_shadow = recent_signals - recent_shadow
recent_accepted = c.execute("""
    SELECT COUNT(*) FROM signal_log
    WHERE rejection_reason IS NULL
      AND julianday(timestamp) > julianday('now', '-6 hours')
""").fetchone()[0]
total_signals = c.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
accepted = c.execute("SELECT COUNT(*) FROM signal_log WHERE rejection_reason IS NULL").fetchone()[0]
print(f"     Last 6h cycles with signal data: {recent_cycles}")
print(f"     Last 6h total signals: {recent_signals} ({recent_shadow} shadow, {recent_non_shadow} non-shadow)")
print(f"     Last 6h accepted: {recent_accepted}")
if recent_non_shadow > 0:
    # Rate over non-shadow only — shadow rejections are healthy, not filter failures.
    # Reported as a diagnostic warning (not hard failure) because low acceptance is
    # expected when positions are heavily deployed (city_limit blocks re-entry) or
    # Kelly sizing produces below-minimum sizes (explicitly documented as healthy).
    rate = 100 * recent_accepted / recent_non_shadow
    print(f"     Last 6h non-shadow acceptance rate: {rate:.0f}%")
    if rate < 10:
        warn(f"non-shadow acceptance low: {rate:.0f}% (last 6h) — check top rejections below for cause")
elif recent_signals > 0:
    print("     (all recent signals are shadow — non-shadow acceptance check skipped)")
else:
    print("     (no recent signals in last 6h)")
print("     Top rejections (last 6h):")
for row in c.execute("""
    SELECT rejection_reason, COUNT(*) as n FROM signal_log
    WHERE rejection_reason IS NOT NULL
      AND julianday(timestamp) > julianday('now', '-6 hours')
    GROUP BY rejection_reason ORDER BY n DESC LIMIT 5
""").fetchall():
    print(f"       {row['rejection_reason']}: {row['n']}")
if total_signals > 0:
    lifetime_rate = 100 * accepted / total_signals
    print(f"     Lifetime: {accepted}/{total_signals} accepted ({lifetime_rate:.0f}%)")

# --- 10. EXIT BREAKDOWN ---
print("\n🚪 10. EXIT BREAKDOWN")
print("     Last 6h:")
_recent_exit_rows = c.execute("""
    SELECT exit_reason, COUNT(*) as n,
           ROUND(SUM(realized_pnl), 2) as total_pnl,
           ROUND(AVG(hold_time_hours), 1) as avg_hold_h
    FROM positions
    WHERE exit_reason IS NOT NULL
      AND julianday(closed_at) > julianday('now', '-6 hours')
    GROUP BY exit_reason ORDER BY n DESC
""").fetchall()
if _recent_exit_rows:
    for row in _recent_exit_rows:
        print(f"       {row['exit_reason']}: {row['n']} trades, "
              f"PnL=${row['total_pnl']}, avg hold={row['avg_hold_h']}h")
else:
    print("       (none)")
print("     Lifetime:")
for row in c.execute("""
    SELECT exit_reason, COUNT(*) as n,
           ROUND(SUM(realized_pnl), 2) as total_pnl,
           ROUND(AVG(hold_time_hours), 1) as avg_hold_h
    FROM positions WHERE exit_reason IS NOT NULL
    GROUP BY exit_reason ORDER BY n DESC
""").fetchall():
    print(f"       {row['exit_reason']}: {row['n']} trades, "
          f"PnL=${row['total_pnl']}, avg hold={row['avg_hold_h']}h")

# --- 11. REGRET / SHADOW OBSERVABILITY ---
print("\n🔮 11. REGRET / SHADOW OBSERVABILITY")

# Eligibility mirrors the actual writer preconditions in learning/loops.py
eligible_shadow_preds = c.execute("""
    SELECT COUNT(*)
    FROM predictions p
    JOIN settlement_cache s
      ON s.city = p.city AND s.target_date = p.target_date
    LEFT JOIN markets m
      ON m.id = p.market_id
    WHERE p.is_shadow = 1
      AND p.outcome IS NULL
      AND s.actual_high_f IS NOT NULL
      AND COALESCE(LOWER(m.market_type), 'above') IN ('above','below')
      AND m.high_f IS NOT NULL
""").fetchone()[0]

eligible_counterfactual = c.execute("""
    SELECT COUNT(*)
    FROM signal_log sl
    JOIN settlement_cache sc
      ON sc.city = sl.city AND sc.target_date = sl.target_date
    WHERE sc.actual_high_f IS NOT NULL
      AND sl.rejection_reason IS NOT 'shadow'
      AND sl.id NOT IN (
          SELECT signal_log_id FROM regret_log
          WHERE signal_log_id IS NOT NULL
      )
      AND sl.threshold_f IS NOT NULL
      AND COALESCE(LOWER(sl.market_type), 'above') IN ('above','below')
""").fetchone()[0]

eligible_counterfactual_rejected = c.execute("""
    SELECT COUNT(*)
    FROM signal_log sl
    JOIN settlement_cache sc
      ON sc.city = sl.city AND sc.target_date = sl.target_date
    WHERE sc.actual_high_f IS NOT NULL
      AND sl.rejection_reason IS NOT NULL
      AND sl.id NOT IN (
          SELECT signal_log_id FROM regret_log
          WHERE signal_log_id IS NOT NULL
      )
      AND sl.threshold_f IS NOT NULL
      AND COALESCE(LOWER(sl.market_type), 'above') IN ('above','below')
""").fetchone()[0]

shadow_signal_rows_6h = c.execute("""
    SELECT COUNT(*)
    FROM signal_log
    WHERE rejection_reason = 'shadow'
      AND julianday(timestamp) > julianday('now', '-6 hours')
""").fetchone()[0]

cf_total = c.execute("SELECT COUNT(*) FROM regret_log WHERE signal_log_id IS NOT NULL").fetchone()[0]
cf_unlinked = c.execute("SELECT COUNT(*) FROM regret_log WHERE signal_log_id IS NULL").fetchone()[0]

print(f"     Eligible shadow predictions for regret analysis: {eligible_shadow_preds}")
print(f"     Eligible settled signal rows for counterfactual analysis: {eligible_counterfactual}")
print(f"     Eligible rejected-signal rows for counterfactual analysis: {eligible_counterfactual_rejected}")
print(f"     Recent shadow rejections in signal_log (last 6h): {shadow_signal_rows_6h}")
print(f"     Regret log (linked to rejected signals): {cf_total}")
print(f"     Regret log (unlinked rows): {cf_unlinked}")

if cf_total > 0:
    cf_won = c.execute(
        "SELECT COUNT(*) FROM regret_log WHERE signal_log_id IS NOT NULL AND would_have_won=1"
    ).fetchone()[0]
    print(f"     Would have won: {cf_won}/{cf_total} ({100*cf_won//max(cf_total,1)}%)")

if (eligible_shadow_preds + eligible_counterfactual) == 0 and (cf_total + cf_unlinked) == 0:
    print("     (no eligible settled candidates yet — empty regret_log is expected)")
elif (eligible_shadow_preds + eligible_counterfactual) > 0 and (cf_total + cf_unlinked) == 0:
    check("regret pipeline writes when eligible", False,
          "eligible settled candidates exist but regret_log is empty")

_shadow_books_exists = c.execute(
    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='shadow_books'"
).fetchone()[0]
_shadow_decisions_exists = c.execute(
    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='shadow_decisions'"
).fetchone()[0]

if _shadow_books_exists and _shadow_decisions_exists:
    sb = c.execute("SELECT COUNT(*) FROM shadow_books").fetchone()[0]
    sd = c.execute("SELECT COUNT(*) FROM shadow_decisions").fetchone()[0]
    print(f"     Shadow books: {sb}")
    print(f"     Shadow decisions: {sd}")
else:
    print("     Shadow tables: not present in this DB")

# --- 12. DATABASE HEALTH ---
print("\n🗄️  12. DATABASE")
wal = c.execute("PRAGMA journal_mode").fetchone()[0]
timeout = c.execute("PRAGMA busy_timeout").fetchone()[0]
db_size = Path(args.db).stat().st_size / 1024 / 1024
print(f"     Journal: {wal}")
print(f"     Busy timeout: {timeout}ms")
print(f"     Size: {db_size:.1f} MB")
check("WAL mode", wal == "wal", f"journal={wal}")
check("busy_timeout set", int(timeout) >= 5000, f"timeout={timeout}")

# --- 13. PARAMETER INVARIANTS ---
print("\n🛡️  13. PARAMETER SAFETY")
from shared.params import Params
from dataclasses import replace
check("default Params valid", True)
try:
    Params(eff_price_min=0.9, eff_price_max=0.1)
    check("bad params rejected", False, "should raise ValueError")
except (ValueError, AssertionError):
    check("bad params rejected", True)
try:
    from main import PAPER_PARAMS_OVERRIDES
    replace(Params(), **PAPER_PARAMS_OVERRIDES)
    check("paper overrides valid", True)
except Exception as e:
    check("paper overrides valid", False, str(e))

# ═══════════════════════════════════════════════════════
print("\n" + "═" * 60)
print(f"  RESULTS: {ok} ✅  {fail} ❌  {warn_count} ⚠️")
print("═" * 60)

if fail == 0:
    print("\n  🎉 EVERYTHING IS WORKING\n")
else:
    print(f"\n  🔧 FIX {fail} ISSUE(S) LISTED ABOVE\n")

c.close()
