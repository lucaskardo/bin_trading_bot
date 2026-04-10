"""
Automated parameter optimization for the weather trading bot.
Exhaustive walk-forward sweep — zero LLM involvement.

Usage:
    python3 scripts/autoresearch.py --config '{"base_std_f": 4.5}'
    python3 scripts/autoresearch.py --sweep
    python3 scripts/autoresearch.py --apply-best
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import statistics
import sys
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.params import PARAMS, Params
from scripts.backtest import _load_backtest_data, _run_backtest_on_data, _get_conn

# ── City set variants ─────────────────────────────────────────────────────────

_DEFAULT_CORE_CITIES = [
    "NYC", "LON", "DAL", "ATL", "CHI", "SEA", "MIA", "HOU", "LA", "SF", "AUS", "DEN"
]
_CITIES_NO_SF = [c for c in _DEFAULT_CORE_CITIES if c != "SF"]
_CITIES_NO_MIA = [c for c in _DEFAULT_CORE_CITIES if c != "MIA"]
_CITIES_PLUS = sorted(set(_DEFAULT_CORE_CITIES) | {"DEN", "AUS", "SF"})  # already in set

# ── Parameter grids ───────────────────────────────────────────────────────────

# Phase 1: single-param sweep — these map to Params dataclass fields
_PARAMS_GRID: dict[str, list] = {
    "base_std_f":               [3.0, 3.5, 4.0, 4.5, 5.0, 5.5, 6.0, 7.0, 8.0],
    "min_executable_edge":      [0.03, 0.04, 0.05, 0.06, 0.07, 0.08, 0.10],
    "temp_scaling_T":           [0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.3],
    "bracket_distance_min_f":   [1.5, 2.0, 2.5, 3.0, 4.0, 5.0],
    "monte_carlo_samples":      [500, 1000, 2000, 5000],
    # Signal filter params (previously untested in sweep)
    "max_spread":               [0.10, 0.15, 0.20],
    "max_side_cost":            [0.75, 0.85, 0.90],
    "cheap_bucket_price":       [0.10, 0.15, 0.20],
    "cheap_bucket_edge_min":    [0.08, 0.12, 0.16],
    "near_settlement_edge":     [0.06, 0.08, 0.10],
    "medium_settlement_edge":   [0.04, 0.06, 0.08],
    "min_confidence":           [0.0, 0.3, 0.6],
    "round_trip_safety_factor": [1.0, 1.5, 2.0],
    # Position sizing & limits
    "max_kelly_fraction":        [0.15, 0.20, 0.25],
    "min_kelly_fraction":        [0.0, 0.05, 0.10],
    "max_position_usd":          [100.0, 200.0, 500.0],
    "max_positions_per_city":    [3, 5, 7],
    # Execution & fees
    "taker_fee_pct":             [0.05, 0.07, 0.10],
    "slippage_buffer_cents":     [1.0, 2.0, 3.0],
    "min_depth_usd":             [100.0, 500.0, 1000.0],
    "min_open_interest":         [0, 100, 500],
    # Price filters
    "eff_price_min":             [0.02, 0.05, 0.10],
    "eff_price_max":             [0.85, 0.90, 0.95],
    "exec_price_min":            [0.02, 0.05, 0.10],
    "exec_price_max":            [0.85, 0.90, 0.95],
    # Exposure & VaR caps
    "max_cluster_exposure_pct":  [0.20, 0.30, 0.40],
    "max_city_exposure_pct":     [0.10, 0.15, 0.20],
    "max_portfolio_var95_pct":   [0.30, 0.50, 0.70],
    # Correlation assumptions
    "same_city_corr":            [0.60, 0.70, 0.80],
    "same_cluster_corr":         [0.30, 0.40, 0.50],
    "cross_cluster_corr":        [0.10, 0.20, 0.30],
    # Staleness & hold limits
    "stale_forecast_hours":      [4.0, 6.0, 8.0],
    "max_hold_hours":            [48.0, 72.0, 96.0],
    # Anomaly & MAE penalties
    "anomaly_z_threshold":       [2.0, 2.5, 3.0],
    "city_mae_penalty_default":  [0.5, 1.0, 1.5],
    "city_mae_penalty_scale":    [0.3, 0.5, 0.7],
    # Risk floor
    "min_bankroll_floor":        [50.0, 100.0, 200.0],
    # Router weights
    "router_w_sharpe":           [0.3, 0.5, 0.7],
    "router_w_calibration":      [0.1, 0.2, 0.3],
    "router_w_exec":             [0.1, 0.2, 0.3],
    "router_w_dd":               [0.1, 0.2, 0.3],
    "router_w_instability":      [0.0, 0.1, 0.2],
}

# Phase 3: strategy-rule variations — passed as config dict overrides
_STRATEGY_GRID: dict[str, list] = {
    "CORE_CITIES": [
        _DEFAULT_CORE_CITIES,
        _CITIES_NO_SF,
        _CITIES_NO_MIA,
        _CITIES_PLUS,
    ],
    "cheap_bucket_threshold":      [0.10, 0.12, 0.15, 0.20],
    "expensive_bucket_threshold":  [0.55, 0.60, 0.65, 0.70],
    "disagreement_high_threshold": [6.0, 7.0, 8.0, 10.0],
    "disagreement_low_threshold":  [2.0, 3.0, 4.0, 5.0],
    "disagreement_high_multiplier": [1.3, 1.5, 1.8, 2.0],
    "disagreement_low_multiplier":  [0.7, 0.8, 0.9],
    "basket_min_group":    [2, 3, 4, 5],
    "basket_max_positions": [3, 4, 5, 7],
    "basket_total_size":   [2.0, 3.0, 4.0, 5.0],
    "convergence_edge_low":  [0.01, 0.02, 0.03],
    "convergence_edge_high": [0.04, 0.05, 0.06, 0.07],
}

# Fields that belong in the Params dataclass (vs strategy config dict)
_PARAMS_FIELDS = set(_PARAMS_GRID.keys())

# Output paths
_RESULTS_TSV = Path(__file__).parent.parent / "data" / "autoresearch_results.tsv"
_TSV_HEADER = (
    "config_json\tavg_pnl_2nd\twin_rate_2nd\ttrades_2nd\ttotal_pnl_full\t"
    "sharpe_full\tpnl_1st\ttrades_1st\tn_trades_full\tpasses_gate\tphase\tdescription"
)


# ── Data helpers ──────────────────────────────────────────────────────────────

def _split_records(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split by target_date into first and second half."""
    dates = sorted(set(r["target_date"] for r in records))
    if len(dates) < 4:
        mid = len(records) // 2
        return records[:mid], records[mid:]
    mid_date = dates[len(dates) // 2]
    first = [r for r in records if r["target_date"] < mid_date]
    second = [r for r in records if r["target_date"] >= mid_date]
    return first, second


def _build_params(config: dict[str, Any]) -> Params:
    """Build a Params instance, applying only fields that exist in Params."""
    fields = {
        k: v for k, v in config.items()
        if k in _PARAMS_FIELDS and not isinstance(v, list)
    }
    try:
        return replace(PARAMS, **fields)
    except Exception:
        return PARAMS


# ── Core experiment runner ────────────────────────────────────────────────────

def _run_experiment(
    records_1st: list[dict],
    records_2nd: list[dict],
    records_all: list[dict],
    config: dict[str, Any],
    conn: Optional[sqlite3.Connection],
) -> dict[str, Any]:
    """Run backtest on 1st half, 2nd half, and full dataset. Returns metrics."""
    params = _build_params(config)
    r1 = _run_backtest_on_data(records_1st, params, conn=conn, config=config)
    r2 = _run_backtest_on_data(records_2nd, params, conn=conn, config=config)
    ra = _run_backtest_on_data(records_all, params, conn=conn, config=config)

    t2 = r2["n_trades"]
    avg_pnl_2nd = r2["total_pnl"] / t2 if t2 > 0 else 0.0

    return {
        "config": config,
        "avg_pnl_2nd": avg_pnl_2nd,
        "win_rate_2nd": r2["win_rate"],
        "trades_2nd": t2,
        "total_pnl_2nd": r2["total_pnl"],
        "total_pnl_full": ra["total_pnl"],
        "sharpe_full": ra["sharpe"],
        "pnl_1st": r1["total_pnl"],
        "trades_1st": r1["n_trades"],
        "n_trades_full": ra["n_trades"],
    }


def _passes_gate(metrics: dict, baseline_avg_pnl: float) -> bool:
    """Safety gate: all criteria must pass to keep an experiment."""
    return (
        metrics["total_pnl_2nd"] > 0
        and metrics["avg_pnl_2nd"] > baseline_avg_pnl
        and metrics["n_trades_full"] >= 80
        and metrics["win_rate_2nd"] >= 0.50
    )


def _result_to_tsv_row(
    metrics: dict,
    passes: bool,
    phase: str,
    description: str,
) -> str:
    config_str = json.dumps(metrics["config"], separators=(",", ":"))
    # Escape any tabs in config_str (safety)
    config_str = config_str.replace("\t", " ")
    return (
        f"{config_str}\t"
        f"{metrics['avg_pnl_2nd']:.6f}\t"
        f"{metrics['win_rate_2nd']:.4f}\t"
        f"{metrics['trades_2nd']}\t"
        f"{metrics['total_pnl_full']:.4f}\t"
        f"{metrics['sharpe_full']:.4f}\t"
        f"{metrics['pnl_1st']:.4f}\t"
        f"{metrics['trades_1st']}\t"
        f"{metrics['n_trades_full']}\t"
        f"{'1' if passes else '0'}\t"
        f"{phase}\t"
        f"{description}"
    )


# ── Phase helpers ─────────────────────────────────────────────────────────────

def _top2_values_for_param(
    phase1_results: list[dict], param_name: str
) -> list:
    """Return top-2 values for param_name ranked by avg_pnl_2nd."""
    relevant = [r for r in phase1_results if param_name in r["config"]]
    if not relevant:
        default = getattr(PARAMS, param_name, None)
        return [default] if default is not None else []
    ranked = sorted(relevant, key=lambda r: r["avg_pnl_2nd"], reverse=True)
    seen: list = []
    for r in ranked:
        val = r["config"][param_name]
        if val not in seen:
            seen.append(val)
        if len(seen) >= 2:
            break
    return seen or [getattr(PARAMS, param_name)]


def _phase2_configs(phase1_results: list[dict]) -> list[dict]:
    """Generate all 2^N combinations of top-2 values for each param grid key."""
    top2: dict[str, list] = {
        p: _top2_values_for_param(phase1_results, p)
        for p in _PARAMS_GRID
    }
    param_names = list(top2.keys())
    value_lists = [top2[p] for p in param_names]
    configs = []
    for combo in product(*value_lists):
        cfg = dict(zip(param_names, combo))
        configs.append(cfg)
    return configs


def _best_config_from(results: list[dict]) -> dict:
    """Return the config with the highest avg_pnl_2nd."""
    if not results:
        return {}
    return max(results, key=lambda r: r["avg_pnl_2nd"])["config"]


def _phase3_configs(best_params_config: dict) -> list[tuple[dict, str]]:
    """Return (config, description) pairs for strategy rule variations."""
    out: list[tuple[dict, str]] = []
    for key, values in _STRATEGY_GRID.items():
        for val in values:
            cfg = dict(best_params_config)
            cfg[key] = val
            if isinstance(val, list):
                desc = f"strategy:{key}={len(val)}_cities"
            else:
                desc = f"strategy:{key}={val}"
            out.append((cfg, desc))
    return out


# ── --config mode ─────────────────────────────────────────────────────────────

def _run_config_mode(config: dict[str, Any]) -> None:
    """Run a single experiment and print the RESULT line to stdout."""
    conn = _get_conn()
    try:
        records = _load_backtest_data(conn)
        if not records:
            print("ERROR\tno_data", flush=True)
            return

        records_1st, records_2nd = _split_records(records)
        metrics = _run_experiment(records_1st, records_2nd, records, config, conn)

        # Machine-readable RESULT line
        print(
            f"RESULT\t"
            f"{metrics['avg_pnl_2nd']:.6f}\t"
            f"{metrics['win_rate_2nd']:.4f}\t"
            f"{metrics['trades_2nd']}\t"
            f"{metrics['total_pnl_full']:.4f}\t"
            f"{metrics['sharpe_full']:.4f}\t"
            f"{metrics['pnl_1st']:.4f}\t"
            f"{metrics['trades_1st']}",
            flush=True,
        )
    finally:
        conn.close()


# ── --sweep mode ──────────────────────────────────────────────────────────────

def _run_sweep_mode() -> None:
    conn = _get_conn()
    try:
        print("[autoresearch] Loading data...", flush=True)
        records = _load_backtest_data(conn)
        if not records:
            print("[autoresearch] No data. Run scripts/backfill.py first.")
            return

        dates = sorted(set(r["target_date"] for r in records))
        print(
            f"[autoresearch] {len(records)} records  "
            f"({dates[0] if dates else '?'} to {dates[-1] if dates else '?'})",
            flush=True,
        )

        records_1st, records_2nd = _split_records(records)
        print(
            f"[autoresearch] Split: {len(records_1st)} first-half / "
            f"{len(records_2nd)} second-half",
            flush=True,
        )

        # Baseline
        baseline_metrics = _run_experiment(records_1st, records_2nd, records, {}, conn)
        baseline_avg_pnl = baseline_metrics["avg_pnl_2nd"]
        print(
            f"[autoresearch] Baseline: avg_pnl_2nd={baseline_avg_pnl:.4f}  "
            f"trades_full={baseline_metrics['n_trades_full']}  "
            f"win_rate_2nd={baseline_metrics['win_rate_2nd']:.1%}",
            flush=True,
        )

        all_rows: list[str] = []
        phase1_results: list[dict] = []
        exp_num = 0

        # ── Phase 1: single-param sweep ───────────────────────────────────────
        total_p1 = sum(len(v) for v in _PARAMS_GRID.values())
        print(
            f"\n[autoresearch] === PHASE 1: single-param sweep "
            f"({total_p1} experiments) ===",
            flush=True,
        )
        print(
            f"{'#':>4}  {'description':<40}  "
            f"{'avg_pnl_2nd':>12}  {'wr_2nd':>7}  "
            f"{'t_full':>7}  {'gate':>4}",
            flush=True,
        )

        for param_name, values in _PARAMS_GRID.items():
            for val in values:
                exp_num += 1
                cfg = {param_name: val}
                desc = f"{param_name}={val}"
                metrics = _run_experiment(records_1st, records_2nd, records, cfg, conn)
                passes = _passes_gate(metrics, baseline_avg_pnl)
                row = _result_to_tsv_row(metrics, passes, "phase1", desc)
                all_rows.append(row)
                phase1_results.append(metrics)

                gate_str = "PASS" if passes else "fail"
                print(
                    f"{exp_num:>4}  {desc:<40}  "
                    f"{metrics['avg_pnl_2nd']:>+12.4f}  "
                    f"{metrics['win_rate_2nd']:>7.1%}  "
                    f"{metrics['n_trades_full']:>7}  "
                    f"{gate_str:>4}",
                    flush=True,
                )

        # ── Phase 2: top-2 combinations ────────────────────────────────────────
        p2_configs = _phase2_configs(phase1_results)
        print(
            f"\n[autoresearch] === PHASE 2: top-2 combinations "
            f"({len(p2_configs)} experiments) ===",
            flush=True,
        )
        phase2_results: list[dict] = []
        for cfg in p2_configs:
            exp_num += 1
            parts = [f"{k}={v}" for k, v in sorted(cfg.items())]
            desc = "combo:" + ",".join(parts)
            metrics = _run_experiment(records_1st, records_2nd, records, cfg, conn)
            passes = _passes_gate(metrics, baseline_avg_pnl)
            row = _result_to_tsv_row(metrics, passes, "phase2", desc)
            all_rows.append(row)
            phase2_results.append(metrics)

            gate_str = "PASS" if passes else "fail"
            print(
                f"{exp_num:>4}  {desc[:40]:<40}  "
                f"{metrics['avg_pnl_2nd']:>+12.4f}  "
                f"{metrics['win_rate_2nd']:>7.1%}  "
                f"{metrics['n_trades_full']:>7}  "
                f"{gate_str:>4}",
                flush=True,
            )

        # Best from phase 1+2 to anchor phase 3
        best_params_cfg = _best_config_from(phase1_results + phase2_results)

        # ── Phase 3: strategy rule variations ─────────────────────────────────
        p3_configs = _phase3_configs(best_params_cfg)
        print(
            f"\n[autoresearch] === PHASE 3: strategy rule variations "
            f"({len(p3_configs)} experiments) ===",
            flush=True,
        )
        phase3_results: list[dict] = []
        for cfg, desc in p3_configs:
            exp_num += 1
            metrics = _run_experiment(records_1st, records_2nd, records, cfg, conn)
            passes = _passes_gate(metrics, baseline_avg_pnl)
            row = _result_to_tsv_row(metrics, passes, "phase3", desc)
            all_rows.append(row)
            phase3_results.append(metrics)

            gate_str = "PASS" if passes else "fail"
            print(
                f"{exp_num:>4}  {desc[:40]:<40}  "
                f"{metrics['avg_pnl_2nd']:>+12.4f}  "
                f"{metrics['win_rate_2nd']:>7.1%}  "
                f"{metrics['n_trades_full']:>7}  "
                f"{gate_str:>4}",
                flush=True,
            )

        # ── Save TSV ──────────────────────────────────────────────────────────
        _RESULTS_TSV.parent.mkdir(parents=True, exist_ok=True)
        with open(_RESULTS_TSV, "w") as f:
            f.write(_TSV_HEADER + "\n")
            for row in all_rows:
                f.write(row + "\n")
        print(f"\n[autoresearch] Saved {len(all_rows)} results → {_RESULTS_TSV}")

        # ── Top 10 ────────────────────────────────────────────────────────────
        all_metrics = phase1_results + phase2_results + phase3_results
        top10 = sorted(all_metrics, key=lambda r: r["avg_pnl_2nd"], reverse=True)[:10]
        print(f"\n{'='*70}")
        print("TOP 10 EXPERIMENTS (ranked by 2nd-half avg_pnl_per_trade)")
        print(f"{'='*70}")
        print(
            f"{'rank':>4}  {'avg_pnl_2nd':>12}  {'wr_2nd':>7}  "
            f"{'t_full':>7}  {'sharpe':>7}  config"
        )
        for rank, m in enumerate(top10, 1):
            cfg_short = {
                k: v for k, v in m["config"].items()
                if not isinstance(v, list)
            }
            print(
                f"{rank:>4}  {m['avg_pnl_2nd']:>+12.4f}  "
                f"{m['win_rate_2nd']:>7.1%}  "
                f"{m['n_trades_full']:>7}  "
                f"{m['sharpe_full']:>7.2f}  "
                f"{cfg_short}"
            )

        # ── Best config JSON ──────────────────────────────────────────────────
        best = _best_config_from(all_metrics)
        # Exclude list values (CORE_CITIES) from the JSON for copy-paste into params.py
        best_for_params = {
            k: v for k, v in best.items()
            if not isinstance(v, list) and k in _PARAMS_FIELDS
        }
        print(f"\n{'='*70}")
        print("BEST CONFIG (copy-paste into shared/params.py):")
        print(json.dumps(best_for_params, indent=2))

        if any(isinstance(v, list) for v in best.values()) or any(
            k not in _PARAMS_FIELDS for k in best
        ):
            strategy_rules = {k: v for k, v in best.items() if k not in _PARAMS_FIELDS}
            print("\nBest strategy rule overrides (config dict):")
            print(json.dumps(strategy_rules, indent=2, default=str))

        print(f"\nTo apply the best config: python3 scripts/autoresearch.py --apply-best")

    finally:
        conn.close()


# ── --apply-best mode ─────────────────────────────────────────────────────────

def _apply_best_mode() -> None:
    """Read best config from TSV, update params.py and strategy files."""
    if not _RESULTS_TSV.exists():
        print(f"[apply-best] No results at {_RESULTS_TSV}. Run --sweep first.")
        return

    # Parse TSV
    rows: list[dict] = []
    with open(_RESULTS_TSV) as f:
        header = f.readline().strip().split("\t")
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= len(header):
                rows.append(dict(zip(header, parts)))

    if not rows:
        print("[apply-best] No rows in TSV.")
        return

    try:
        best_row = max(rows, key=lambda r: float(r.get("avg_pnl_2nd", "-999")))
    except (ValueError, KeyError):
        print("[apply-best] Could not parse avg_pnl_2nd from TSV.")
        return

    best_config = json.loads(best_row["config_json"])
    print(f"\nBest experiment: avg_pnl_2nd={float(best_row['avg_pnl_2nd']):.4f}  "
          f"phase={best_row.get('phase', '?')}  desc={best_row.get('description', '?')}")
    print(f"\nConfig:\n{json.dumps(best_config, indent=2, default=str)}\n")

    changes = _compute_param_changes(best_config)
    strategy_changes = _compute_strategy_rule_changes(best_config)

    if not changes and not strategy_changes:
        print("No changes needed (best config matches current defaults).")
        return

    if changes:
        print("Proposed changes to shared/params.py:")
        for c in changes:
            print(f"  {c}")
    if strategy_changes:
        print("\nProposed strategy rule changes (strategies/value_entry.py):")
        for c in strategy_changes:
            print(f"  {c}")

    try:
        response = input("\nApply these changes? [y/N] ").strip().lower()
    except EOFError:
        response = "n"

    if response != "y":
        print("Aborted.")
        return

    if changes:
        _write_params_changes(best_config)
    if strategy_changes:
        _write_strategy_rule_changes(best_config)
    print("\nChanges applied successfully.")


def _compute_param_changes(best_config: dict) -> list[str]:
    """Return list of change descriptions for Params fields."""
    params_path = Path(__file__).parent.parent / "shared" / "params.py"
    content = params_path.read_text()
    changes: list[str] = []

    field_specs = [
        ("base_std_f",               r"(base_std_f: float = )([0-9.]+)"),
        ("min_executable_edge",      r"(min_executable_edge: float = )([0-9.]+)"),
        ("temp_scaling_T",           r"(temp_scaling_T: float = )([0-9.]+)"),
        ("bracket_distance_min_f",   r"(bracket_distance_min_f: float = )([0-9.]+)"),
        ("monte_carlo_samples",      r"(monte_carlo_samples: int = )([0-9]+)"),
        ("max_spread",               r"(max_spread: float = )([0-9.]+)"),
        ("max_side_cost",            r"(max_side_cost: float = )([0-9.]+)"),
        ("cheap_bucket_price",       r"(cheap_bucket_price: float = )([0-9.]+)"),
        ("cheap_bucket_edge_min",    r"(cheap_bucket_edge_min: float = )([0-9.]+)"),
        ("near_settlement_edge",     r"(near_settlement_edge: float = )([0-9.]+)"),
        ("medium_settlement_edge",   r"(medium_settlement_edge: float = )([0-9.]+)"),
        ("min_confidence",           r"(min_confidence: float = )([0-9.]+)"),
        ("round_trip_safety_factor", r"(round_trip_safety_factor: float = )([0-9.]+)"),
    ]

    for field, pattern in field_specs:
        if field not in best_config:
            continue
        m = re.search(pattern, content)
        if not m:
            continue
        current_val = m.group(2)
        if field == "monte_carlo_samples":
            new_val = str(int(best_config[field]))
        else:
            new_val = str(float(best_config[field]))
            # Remove trailing zeros for cleanliness
            if "." in new_val:
                new_val = new_val.rstrip("0").rstrip(".")
                if "." not in new_val:
                    new_val += ".0"
        if current_val != new_val:
            changes.append(f"shared/params.py  {field}: {current_val} → {new_val}")

    return changes


def _write_params_changes(best_config: dict) -> None:
    params_path = Path(__file__).parent.parent / "shared" / "params.py"
    content = params_path.read_text()

    field_specs = [
        ("base_std_f",               r"(base_std_f: float = )([0-9.]+)"),
        ("min_executable_edge",      r"(min_executable_edge: float = )([0-9.]+)"),
        ("temp_scaling_T",           r"(temp_scaling_T: float = )([0-9.]+)"),
        ("bracket_distance_min_f",   r"(bracket_distance_min_f: float = )([0-9.]+)"),
        ("monte_carlo_samples",      r"(monte_carlo_samples: int = )([0-9]+)"),
        ("max_spread",               r"(max_spread: float = )([0-9.]+)"),
        ("max_side_cost",            r"(max_side_cost: float = )([0-9.]+)"),
        ("cheap_bucket_price",       r"(cheap_bucket_price: float = )([0-9.]+)"),
        ("cheap_bucket_edge_min",    r"(cheap_bucket_edge_min: float = )([0-9.]+)"),
        ("near_settlement_edge",     r"(near_settlement_edge: float = )([0-9.]+)"),
        ("medium_settlement_edge",   r"(medium_settlement_edge: float = )([0-9.]+)"),
        ("min_confidence",           r"(min_confidence: float = )([0-9.]+)"),
        ("round_trip_safety_factor", r"(round_trip_safety_factor: float = )([0-9.]+)"),
    ]

    for field, pattern in field_specs:
        if field not in best_config:
            continue
        if field == "monte_carlo_samples":
            new_val = str(int(best_config[field]))
        else:
            v = float(best_config[field])
            # Format to keep it readable
            new_val = f"{v:.4f}".rstrip("0").rstrip(".")
            if "." not in new_val:
                new_val += ".0"
        content = re.sub(pattern, lambda mo, nv=new_val: mo.group(1) + nv, content)

    params_path.write_text(content)
    print(f"  Updated {params_path}")


def _compute_strategy_rule_changes(best_config: dict) -> list[str]:
    """Return list of change descriptions for value_entry.py strategy rules."""
    ve_path = Path(__file__).parent.parent / "strategies" / "value_entry.py"
    content = ve_path.read_text()
    changes: list[str] = []

    rule_specs = [
        ("expensive_bucket_threshold",
         r"(if market_price >= )([0-9.]+)(:\s*\n\s*continue)",
         "{prefix}{val}{suffix}"),
        ("cheap_bucket_threshold",
         r"(if market_price < )([0-9.]+)(:\s*\n\s*_base_min_edge = max)",
         "{prefix}{val}{suffix}"),
    ]

    for key, pattern, _ in rule_specs:
        if key not in best_config:
            continue
        m = re.search(pattern, content)
        if not m:
            continue
        current_val = m.group(2)
        new_val = str(float(best_config[key]))
        if "." not in new_val:
            new_val += ".0"
        if current_val != new_val:
            changes.append(
                f"strategies/value_entry.py  {key}: {current_val} → {new_val}"
            )

    return changes


def _write_strategy_rule_changes(best_config: dict) -> None:
    ve_path = Path(__file__).parent.parent / "strategies" / "value_entry.py"
    content = ve_path.read_text()

    if "expensive_bucket_threshold" in best_config:
        new_val = str(float(best_config["expensive_bucket_threshold"]))
        content = re.sub(
            r"(if market_price >= )([0-9.]+)(:\s*\n\s*continue)",
            lambda m: m.group(1) + new_val + m.group(3),
            content,
        )

    if "cheap_bucket_threshold" in best_config:
        new_val = str(float(best_config["cheap_bucket_threshold"]))
        content = re.sub(
            r"(if market_price < )([0-9.]+)(:\s*\n\s*_base_min_edge = max)",
            lambda m: m.group(1) + new_val + m.group(3),
            content,
        )

    ve_path.write_text(content)
    print(f"  Updated {ve_path}")


# ── Entry point ────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Exhaustive walk-forward parameter optimizer (no LLM)"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--config",
        metavar="JSON",
        help="JSON string of param overrides for a single experiment",
    )
    group.add_argument(
        "--sweep",
        action="store_true",
        help="Run full exhaustive sweep (all phases)",
    )
    group.add_argument(
        "--apply-best",
        dest="apply_best",
        action="store_true",
        help="Read best config from results TSV and apply to params.py",
    )
    args = parser.parse_args()

    if args.apply_best:
        _apply_best_mode()
        return

    if args.sweep:
        _run_sweep_mode()
        return

    # --config mode
    try:
        config = json.loads(args.config)
    except json.JSONDecodeError as e:
        print(f"ERROR\tinvalid_json: {e}", file=sys.stderr)
        sys.exit(1)
    _run_config_mode(config)


if __name__ == "__main__":
    main()
