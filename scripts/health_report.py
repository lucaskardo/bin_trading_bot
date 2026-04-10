"""
Health report generator — writes data/health_report.json.

Fields: timestamp, process_alive, bankroll, positions_open,
        won/lost counts, exit_mix, forecast_freshness_hours,
        recommendation (HEALTHY/DEGRADED/CRITICAL).

Usage:
    python3 scripts/health_report.py [--db data/paper_bot.db]
    # or wire into watchdog (try/except wrapped)
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(_ROOT))


def generate_health_report(conn, out_path: Path | None = None) -> dict:
    """Build and write the health report. Returns the report dict.

    NEVER raises — all errors are caught and reflected in the report.
    """
    if out_path is None:
        out_path = _ROOT / "data" / "health_report.json"

    report: dict = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "process_alive": False,
        "bankroll": 0.0,
        "positions_open": 0,
        "won": 0,
        "lost": 0,
        "exit_mix": {},
        "forecast_freshness_hours": None,
        "recommendation": "CRITICAL",
    }

    try:
        # Portfolio
        row = conn.execute(
            "SELECT bankroll FROM portfolio WHERE id=1"
        ).fetchone()
        if row:
            report["bankroll"] = round(float(row["bankroll"]), 2)

        # Positions
        report["positions_open"] = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status NOT IN "
            "('WON','LOST','EXITED_CONVERGENCE','EXITED_STOP','EXITED_PRE_SETTLEMENT')"
        ).fetchone()[0]

        report["won"] = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status='WON'"
        ).fetchone()[0]

        report["lost"] = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status='LOST'"
        ).fetchone()[0]

        # Exit mix (last 50 closed positions)
        exit_rows = conn.execute(
            """SELECT exit_reason, COUNT(*) as n
               FROM positions
               WHERE exit_reason IS NOT NULL
               GROUP BY exit_reason
               ORDER BY n DESC
               LIMIT 10"""
        ).fetchall()
        report["exit_mix"] = {r["exit_reason"]: r["n"] for r in exit_rows} if exit_rows else {}

        # Forecast freshness
        last_fc = conn.execute(
            "SELECT MAX(fetched_at) FROM forecasts"
        ).fetchone()[0]
        if last_fc:
            try:
                last_dt = datetime.fromisoformat(last_fc.replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                delta_h = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600
                report["forecast_freshness_hours"] = round(delta_h, 1)
            except Exception:
                pass

        # Process alive check
        pid_path = _ROOT / "data" / "bot.pid"
        if pid_path.exists():
            try:
                pid = int(pid_path.read_text().strip())
                os.kill(pid, 0)
                report["process_alive"] = True
            except (ValueError, ProcessLookupError, OSError):
                report["process_alive"] = False

        # Recommendation
        bankroll = report["bankroll"]
        freshness = report["forecast_freshness_hours"]

        if bankroll <= 0:
            report["recommendation"] = "CRITICAL"
        elif not report["process_alive"] and bankroll > 0:
            report["recommendation"] = "DEGRADED"
        elif freshness is not None and freshness > 12:
            report["recommendation"] = "DEGRADED"
        else:
            report["recommendation"] = "HEALTHY"

    except Exception as exc:
        report["error"] = str(exc)
        report["recommendation"] = "CRITICAL"

    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2))
    except Exception:
        pass

    return report


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Write data/health_report.json")
    parser.add_argument("--db", default=str(_ROOT / "data" / "paper_bot.db"),
                        help="DB path (default: data/paper_bot.db)")
    parser.add_argument("--out", default=str(_ROOT / "data" / "health_report.json"),
                        help="Output JSON path")
    args = parser.parse_args()

    import sqlite3
    from state.db import init_db
    conn = init_db(Path(args.db))
    report = generate_health_report(conn, out_path=Path(args.out))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
