from pathlib import Path


def test_watchdog_uses_bot_pid_as_authority_and_not_launcher_pid():
    src = Path("scripts/paper_watchdog.sh").read_text(encoding="utf-8")
    assert 'BOT_PIDFILE="data/bot.pid"' in src
    assert 'LAUNCH_PIDFILE="data/paper.pid"' in src
    assert 'authoritative_pid()' in src
    assert 'echo "$LAUNCH_PID" > "$LAUNCH_PIDFILE"' in src
    assert 'echo "$LAUNCH_PID" > "$BOT_PIDFILE"' not in src
    assert "MAIN_SCRIPT=" in src
    assert "process_matches_repo_main" in src
    assert "pgrep -f" not in src
    assert 'python3 -u "$MAIN_SCRIPT" --paper --loop' in src or 'caffeinate -ims python3 -u "$MAIN_SCRIPT" --paper --loop' in src


def test_launchd_plist_has_no_embedded_shell_control_operators():
    plist = Path("scripts/com.lucaskay.paperbot.watchdog.plist")
    if not plist.exists():
        return
    src = plist.read_text(encoding="utf-8")
    assert "&&" not in src
    assert ">>" not in src
    assert "<key>WorkingDirectory</key>" in src
    assert "<key>StandardOutPath</key>" in src
    assert "<key>StandardErrorPath</key>" in src
