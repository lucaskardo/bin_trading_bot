"""Export learning state from paper_bot.db to human-readable markdown files.

Writes:
  data/learning_state.md           — for Karpathy to read before experiments
  .claude/rules/validated-params.md — auto-loaded into Claude Code sessions
  .claude/rules/failed-experiments.md — experiments already tried (don't repeat)

Run after each overnight session before launching autoresearch.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path("data/paper_bot.db")
KARPATHY_TSV = Path("data/karpathy_results.tsv")
LEARNING_STATE_OUT = Path("data/learning_state.md")
VALIDATED_PARAMS_OUT = Path(".claude/rules/validated-params.md")
FAILED_EXPERIMENTS_OUT = Path(".claude/rules/failed-experiments.md")


def _open_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _param_versions_section(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT version, key, old_value, new_value, improvement_pct, evidence_n, applied_at "
        "FROM param_versions ORDER BY applied_at DESC LIMIT 20"
    ).fetchall()
    if not rows:
        return "## Parameter Evolution\n\n_No param changes yet (need 50+ settlements to activate)._\n"

    lines = ["## Parameter Evolution (last 20 changes)\n"]
    lines.append("| Version | Key | Old | New | Improvement | Evidence N | Applied |")
    lines.append("|---------|-----|-----|-----|-------------|------------|---------|")
    for r in rows:
        lines.append(
            f"| {r['version']} | {r['key']} | {r['old_value']:.4f} | {r['new_value']:.4f} "
            f"| {r['improvement_pct']:.1f}% | {r['evidence_n']} | {r['applied_at'][:10]} |"
        )
    return "\n".join(lines) + "\n"


def _promoted_params_section(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT key, value, source_exp, promoted_at FROM promoted_params ORDER BY promoted_at DESC"
    ).fetchall()
    if not rows:
        return "## Promoted Parameters\n\n_No parameters promoted from autoresearch yet._\n"

    lines = ["## Promoted Parameters (active overrides)\n"]
    lines.append("| Key | Value | Source Experiment | Promoted |")
    lines.append("|-----|-------|-------------------|----------|")
    for r in rows:
        lines.append(
            f"| {r['key']} | {r['value']:.4f} | {r['source_exp'] or 'unknown'} | {r['promoted_at'][:10]} |"
        )
    return "\n".join(lines) + "\n"


def _worst_trade_outcomes_section(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT city, model_name, forecast_error, lead_hours, was_edge_real, outcome, pnl, timestamp "
        "FROM trade_outcomes WHERE forecast_error IS NOT NULL "
        "ORDER BY ABS(forecast_error) DESC LIMIT 10"
    ).fetchall()
    if not rows:
        return "## Worst Forecast Errors\n\n_No settled trades yet._\n"

    lines = ["## Worst Forecast Errors (top 10 by |error|)\n"]
    lines.append("| City | Model | Error (°F) | Lead Hours | Edge Real | Outcome | PnL | Date |")
    lines.append("|------|-------|-----------|------------|-----------|---------|-----|------|")
    for r in rows:
        edge = "yes" if r["was_edge_real"] else "no"
        lines.append(
            f"| {r['city']} | {r['model_name'] or 'n/a'} | {r['forecast_error']:.1f} "
            f"| {r['lead_hours'] or 'n/a'} | {edge} | {r['outcome']} "
            f"| ${r['pnl']:.2f} | {r['timestamp'][:10]} |"
        )
    return "\n".join(lines) + "\n"


def _city_mae_section(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT city, AVG(ABS(forecast_error)) AS mae, COUNT(*) AS n "
        "FROM trade_outcomes WHERE forecast_error IS NOT NULL "
        "GROUP BY city HAVING n >= 3 ORDER BY mae DESC"
    ).fetchall()
    if not rows:
        return "## City-Level MAE (from settled trades)\n\n_No settled trades with forecast errors yet._\n"

    lines = ["## City-Level MAE (from settled trades)\n"]
    lines.append("| City | MAE (°F) | Sample N |")
    lines.append("|------|----------|----------|")
    for r in rows:
        lines.append(f"| {r['city']} | {r['mae']:.2f} | {r['n']} |")
    return "\n".join(lines) + "\n"


def _failed_experiments_from_tsv() -> list[dict]:
    """Read karpathy_results.tsv and return revert/failed rows."""
    if not KARPATHY_TSV.exists():
        return []
    results = []
    with KARPATHY_TSV.open() as f:
        lines = f.readlines()
    if len(lines) < 2:
        return []
    header = lines[0].strip().split("\t")
    for line in lines[1:]:
        parts = line.strip().split("\t")
        if not parts or len(parts) < len(header):
            continue
        row = dict(zip(header, parts))
        if row.get("status", "").lower() in ("revert", "failed", "skip"):
            results.append(row)
    return results


def generate_learning_state(conn: sqlite3.Connection) -> str:
    now = datetime.now(timezone.utc).isoformat()
    sections = [
        f"# Learning State\n\n_Generated: {now}_\n",
        _param_versions_section(conn),
        _promoted_params_section(conn),
        _worst_trade_outcomes_section(conn),
        _city_mae_section(conn),
    ]
    return "\n---\n\n".join(sections)


def generate_validated_params(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT key, value, source_exp, promoted_at FROM promoted_params ORDER BY promoted_at DESC"
    ).fetchall()
    evolutions = conn.execute(
        "SELECT key, old_value, new_value, improvement_pct, evidence_n, applied_at "
        "FROM param_versions ORDER BY applied_at DESC LIMIT 20"
    ).fetchall()

    now = datetime.now(timezone.utc).isoformat()
    lines = [
        "---",
        "name: validated-params",
        "description: Parameters validated by paper trading and autoresearch — do not revert",
        "type: reference",
        "---",
        "",
        f"_Generated: {now}_",
        "",
    ]

    if rows:
        lines += [
            "## Promoted Parameters (autoresearch → live)",
            "",
            "These were validated by backtest and promoted. Load at runtime via `load_promoted_params()`.",
            "",
            "| Key | Value | Source | Promoted |",
            "|-----|-------|--------|----------|",
        ]
        for r in rows:
            lines.append(
                f"| {r['key']} | {r['value']:.4f} | {r['source_exp'] or 'unknown'} | {r['promoted_at'][:10]} |"
            )
        lines.append("")
    else:
        lines += ["## Promoted Parameters", "", "_None yet._", ""]

    if evolutions:
        lines += [
            "## Self-Evolved Parameters (live evolve_params)",
            "",
            "These were self-tuned by `evolve_params()` from settled paper trades.",
            "",
            "| Key | Old | New | Improvement | N Trades | Applied |",
            "|-----|-----|-----|-------------|----------|---------|",
        ]
        for r in evolutions:
            lines.append(
                f"| {r['key']} | {r['old_value']:.4f} | {r['new_value']:.4f} "
                f"| {r['improvement_pct']:.1f}% | {r['evidence_n']} | {r['applied_at'][:10]} |"
            )
    else:
        lines += ["## Self-Evolved Parameters", "", "_None yet (need 50+ settlements)._"]

    return "\n".join(lines) + "\n"


def generate_failed_experiments() -> str:
    failed = _failed_experiments_from_tsv()
    now = datetime.now(timezone.utc).isoformat()
    lines = [
        "---",
        "name: failed-experiments",
        "description: Autoresearch experiments that were reverted — do not repeat",
        "type: reference",
        "---",
        "",
        f"_Generated: {now}_",
        "",
    ]

    if not failed:
        lines += [
            "## Reverted Experiments",
            "",
            "_No reverted experiments yet. karpathy_results.tsv is empty or missing._",
        ]
    else:
        lines += [
            "## Reverted Experiments (do not repeat)",
            "",
            "| Commit | Avg PnL | Status | Description |",
            "|--------|---------|--------|-------------|",
        ]
        for r in failed:
            lines.append(
                f"| {r.get('commit', 'n/a')} | {r.get('avg_pnl_2nd', 'n/a')} "
                f"| {r.get('status', 'n/a')} | {r.get('description', 'n/a')} |"
            )

    return "\n".join(lines) + "\n"


def main() -> None:
    if not DB_PATH.exists():
        print(f"ERROR: {DB_PATH} not found. Run paper trading first.")
        return

    conn = _open_db()

    learning_state = generate_learning_state(conn)
    LEARNING_STATE_OUT.write_text(learning_state)
    print(f"Wrote {LEARNING_STATE_OUT}")

    VALIDATED_PARAMS_OUT.parent.mkdir(parents=True, exist_ok=True)
    validated = generate_validated_params(conn)
    VALIDATED_PARAMS_OUT.write_text(validated)
    print(f"Wrote {VALIDATED_PARAMS_OUT}")

    failed = generate_failed_experiments()
    FAILED_EXPERIMENTS_OUT.write_text(failed)
    print(f"Wrote {FAILED_EXPERIMENTS_OUT}")

    conn.close()


if __name__ == "__main__":
    main()
