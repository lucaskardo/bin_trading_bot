"""
Phase 1 — Snapshot shape validator.

Reads N random snapshots from experiment_platform.db and verifies their shape
against current Signal / Params / FrontierEvaluator.

Usage:
    python3 scripts/validate_snapshot_shape.py [--n 30]

Exit code 0 if all checks pass; exit code 1 if any snapshot fails a check.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import random
import sqlite3
import sys
import traceback
from pathlib import Path

# ── project root on path ────────────────────────────────────────────────────
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.types import ExperimentVariant, dict_to_snapshot
from experiments.engine import FrontierEvaluator, _reconstruct_signals
from strategies.base import Signal
from shared.params import Params

# ── constants ────────────────────────────────────────────────────────────────
DB_PATH = ROOT / "data" / "experiment_platform.db"

_KNOWN_REGIMES = {"STABLE", "TRANSITIONAL", "VOLATILE", "unknown"}

_SIGNAL_REQUIRED_FIELDS: set[str] = {
    f.name
    for f in dataclasses.fields(Signal)
    if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING  # type: ignore[misc]
}

_SIGNAL_ALL_FIELDS: set[str] = set(Signal.__dataclass_fields__)

_CURRENT_PARAMS_FIELDS: set[str] = {f.name for f in dataclasses.fields(Params())}


# ── result containers ────────────────────────────────────────────────────────

class CheckResult:
    def __init__(self, check_name: str):
        self.check_name = check_name
        self.passed = True
        self.details: list[str] = []

    def fail(self, msg: str) -> None:
        self.passed = False
        self.details.append(msg)


class SnapshotReport:
    def __init__(self, snapshot_id: str):
        self.snapshot_id = snapshot_id
        self.checks: list[CheckResult] = []
        self.fatal = False

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    def add(self, check: CheckResult) -> None:
        self.checks.append(check)

    def failed_checks(self) -> list[CheckResult]:
        return [c for c in self.checks if not c.passed]


# ── individual checks ────────────────────────────────────────────────────────

def check_json_parse(snap_id: str, row: dict) -> CheckResult:
    """Check 1: all _json columns parse without error."""
    c = CheckResult("json_parse")
    json_cols = [k for k in row if k.endswith("_json")]
    for col in json_cols:
        val = row.get(col)
        if val is None:
            continue
        try:
            json.loads(val)
        except (json.JSONDecodeError, TypeError) as e:
            c.fail(f"column '{col}' failed JSON parse: {e}")
    return c


def check_signal_reconstruction(signals_json: str) -> tuple[CheckResult, list[Signal]]:
    """Check 2: Signal objects reconstruct without exception."""
    c = CheckResult("signal_reconstruction")
    signals: list[Signal] = []
    try:
        raw = json.loads(signals_json)
        signals = _reconstruct_signals(raw)
    except Exception as e:
        c.fail(f"_reconstruct_signals raised: {e}\n{traceback.format_exc()}")
    return c, signals


def check_signal_required_fields(signals: list[Signal]) -> CheckResult:
    """Check 3: every reconstructed Signal has all required fields."""
    c = CheckResult("signal_required_fields")
    for i, sig in enumerate(signals):
        sig_dict = dataclasses.asdict(sig)
        missing = _SIGNAL_REQUIRED_FIELDS - set(sig_dict.keys())
        if missing:
            c.fail(f"signal[{i}] ticker={sig.ticker!r} missing required fields: {sorted(missing)}")
    return c


def check_evaluate_variant(conn: sqlite3.Connection, snap_row: dict) -> CheckResult:
    """Check 4: evaluate_variant with empty overrides returns without crashing."""
    c = CheckResult("evaluate_variant")
    try:
        snap = dict_to_snapshot(snap_row)
        variant = ExperimentVariant(name="baseline", params_overrides={})
        evaluator = FrontierEvaluator(experiment_conn=conn)
        evaluator.evaluate_variant(snap, variant)
    except Exception as e:
        c.fail(f"evaluate_variant raised: {e}\n{traceback.format_exc()}")
    return c


def check_markets_json(markets_json: str) -> CheckResult:
    """Check 5: markets_json is valid JSON; entries have 'ticker' or 'id'."""
    c = CheckResult("markets_json_shape")
    try:
        markets = json.loads(markets_json)
        if not isinstance(markets, list):
            c.fail(f"markets_json is not a list: type={type(markets).__name__}")
            return c
        for i, m in enumerate(markets):
            if not isinstance(m, dict):
                c.fail(f"markets_json[{i}] is not a dict")
                continue
            if "ticker" not in m and "id" not in m:
                c.fail(f"markets_json[{i}] has neither 'ticker' nor 'id': keys={sorted(m.keys())}")
    except Exception as e:
        c.fail(f"markets_json parse error: {e}")
    return c


def check_forecasts_summary_json(forecasts_json: str) -> CheckResult:
    """Check 6: forecasts_summary_json is valid JSON."""
    c = CheckResult("forecasts_summary_json")
    try:
        data = json.loads(forecasts_json)
        if not isinstance(data, list):
            c.fail(f"forecasts_summary_json is not a list: type={type(data).__name__}")
    except Exception as e:
        c.fail(f"forecasts_summary_json parse error: {e}")
    return c


def check_regime(regime_value: str) -> CheckResult:
    """Check 7: regime is a known value or 'unknown'."""
    c = CheckResult("regime_value")
    if regime_value not in _KNOWN_REGIMES:
        c.fail(
            f"regime={regime_value!r} is not in known values: {sorted(_KNOWN_REGIMES)}"
        )
    return c


def check_component_health_json(health_json: str) -> CheckResult:
    """Check 8: component_health_json is valid JSON."""
    c = CheckResult("component_health_json")
    try:
        data = json.loads(health_json)
        if not isinstance(data, dict):
            c.fail(f"component_health_json is not a dict: type={type(data).__name__}")
    except Exception as e:
        c.fail(f"component_health_json parse error: {e}")
    return c


def check_params_snapshot_keys(params_json: str) -> CheckResult:
    """Check 9: params_snapshot keys vs current Params fields.

    FAIL if snapshot has keys NOT in current Params (renamed/removed).
    INFO (no fail) if current Params has keys NOT in snapshot (Params grew).
    """
    c = CheckResult("params_snapshot_keys")
    try:
        snap_params = json.loads(params_json)
        snap_fields = set(snap_params.keys())

        extra_in_snap = snap_fields - _CURRENT_PARAMS_FIELDS
        missing_in_snap = _CURRENT_PARAMS_FIELDS - snap_fields

        if extra_in_snap:
            c.fail(
                f"params_snapshot has keys NOT in current Params (possibly renamed/removed): "
                f"{sorted(extra_in_snap)}"
            )
        if missing_in_snap:
            # Informational only — params can grow
            c.details.append(
                f"[INFO] {len(missing_in_snap)} params in current Params not in snapshot "
                f"(Params grew): {sorted(missing_in_snap)}"
            )
    except Exception as e:
        c.fail(f"params_json parse error: {e}")
    return c


# ── main validation loop ─────────────────────────────────────────────────────

def validate_snapshots(n: int) -> tuple[list[SnapshotReport], int]:
    """Run all checks on N random snapshots. Returns (reports, total_in_db)."""
    if not DB_PATH.exists():
        print(f"ERROR: DB not found at {DB_PATH}", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row

    total = conn.execute("SELECT COUNT(*) FROM experiment_snapshots").fetchone()[0]
    ids = [r[0] for r in conn.execute("SELECT snapshot_id FROM experiment_snapshots").fetchall()]
    sample = random.sample(ids, min(n, len(ids)))

    reports: list[SnapshotReport] = []

    for snap_id in sample:
        row = dict(conn.execute(
            "SELECT * FROM experiment_snapshots WHERE snapshot_id=?", (snap_id,)
        ).fetchone())

        report = SnapshotReport(snap_id)

        # Check 1 — JSON parse
        report.add(check_json_parse(snap_id, row))

        # Check 2 — Signal reconstruction
        c2, signals = check_signal_reconstruction(row.get("signals_json", "[]"))
        report.add(c2)
        if not c2.passed:
            report.fatal = True
            reports.append(report)
            continue  # can't do signal checks without signals

        # Check 3 — Signal required fields
        report.add(check_signal_required_fields(signals))

        # Check 4 — evaluate_variant
        report.add(check_evaluate_variant(conn, row))

        # Check 5 — markets_json shape
        report.add(check_markets_json(row.get("markets_json", "[]")))

        # Check 6 — forecasts_summary_json
        report.add(check_forecasts_summary_json(row.get("forecasts_summary_json", "[]")))

        # Check 7 — regime value
        report.add(check_regime(row.get("regime", "") or ""))

        # Check 8 — component_health_json
        report.add(check_component_health_json(row.get("component_health_json", "{}")))

        # Check 9 — params_snapshot keys
        report.add(check_params_snapshot_keys(row.get("params_json", "{}")))

        reports.append(report)

    conn.close()
    return reports, total


def print_report(reports: list[SnapshotReport], total_in_db: int, n: int) -> bool:
    """Print structured report. Returns True if all passed."""
    passed = sum(1 for r in reports if r.passed)
    failed = len(reports) - passed
    fail_pct = failed / max(len(reports), 1) * 100

    print("=" * 70)
    print(f"SNAPSHOT SHAPE VALIDATION REPORT")
    print(f"  DB total:   {total_in_db} snapshots")
    print(f"  Inspected:  {len(reports)}")
    print(f"  Passed:     {passed}")
    print(f"  Failed:     {failed}  ({fail_pct:.1f}%)")
    print("=" * 70)

    if fail_pct > 20:
        print(
            f"\nWARNING: {fail_pct:.1f}% failure rate exceeds 20% threshold. "
            "Recommend stopping before Phase 2 wipe."
        )

    # Print failures
    for report in reports:
        if report.passed:
            continue
        print(f"\nFAIL  snapshot_id={report.snapshot_id}")
        if report.fatal:
            print("  [FATAL — further checks skipped]")
        for check in report.failed_checks():
            print(f"  check={check.check_name}")
            for detail in check.details:
                print(f"    {detail}")

    # Print INFO lines even for passing snapshots
    info_printed = False
    for report in reports:
        for check in report.checks:
            for detail in check.details:
                if detail.startswith("[INFO]"):
                    if not info_printed:
                        print("\nINFO (non-failing):")
                        info_printed = True
                    # Deduplicate: only print once per unique info message
                    break  # one INFO per check per snapshot is enough

    # Summarise INFO across all passing snapshots for params
    params_info: set[str] = set()
    for report in reports:
        for check in report.checks:
            if check.check_name == "params_snapshot_keys":
                for detail in check.details:
                    if detail.startswith("[INFO]"):
                        params_info.add(detail)
    if params_info:
        print("\nParams growth summary (new fields added since these snapshots — informational):")
        for msg in sorted(params_info):
            print(f"  {msg}")

    print("\n" + "=" * 70)
    if failed == 0:
        print("RESULT: ALL CHECKS PASSED — ready for Phase 2")
    else:
        print("RESULT: FAILURES DETECTED — review above and fix brain.py before Phase 2 wipe")
    print("=" * 70)

    return failed == 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate experiment snapshot shapes")
    parser.add_argument("--n", type=int, default=30, help="Number of snapshots to inspect")
    args = parser.parse_args()

    reports, total = validate_snapshots(args.n)
    all_passed = print_report(reports, total, args.n)
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
