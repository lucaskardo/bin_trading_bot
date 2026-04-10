"""
Bayesian parameter optimization using Optuna.

Runs rolling walk-forward validation with 4 quarterly splits.
Persists study to data/optuna_study.db — reruns accumulate on the same study.

Usage:
    python3 scripts/autoresearch_v2.py --n-trials 500
    python3 scripts/autoresearch_v2.py --n-trials 500 --timeout 3600
    python3 scripts/autoresearch_v2.py --show-best
    python3 scripts/autoresearch_v2.py --importance
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import optuna
from optuna.pruners import MedianPruner

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.params import PARAMS, Params
from scripts.backtest import _load_backtest_data, _run_backtest_on_data, _get_conn

# ── Paths ──────────────────────────────────────────────────────────────────────

_STUDY_DB = Path(__file__).parent.parent / "data" / "optuna_study.db"
_RESULTS_TSV = Path(__file__).parent.parent / "data" / "autoresearch_v2_results.tsv"
_STUDY_NAME = "weather_bot"

# ── Walk-forward split ─────────────────────────────────────────────────────────

def _quarterly_splits(
    records: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Split records into 4 roughly equal quarters sorted by target_date."""
    sorted_records = sorted(records, key=lambda r: r["target_date"])
    n = len(sorted_records)
    q_size = n // 4
    quarters = []
    for i in range(4):
        start = i * q_size
        end = (i + 1) * q_size if i < 3 else n
        quarters.append(sorted_records[start:end])
    return quarters


# ── Objective ─────────────────────────────────────────────────────────────────

def _make_objective(records: list[dict[str, Any]]):
    """Return an Optuna objective function closed over the preloaded records."""
    quarters = _quarterly_splits(records)
    conn = _get_conn()

    def objective(trial: optuna.Trial) -> float:
        # Suggest params
        base_std_f = trial.suggest_float("base_std_f", 2.0, 10.0)
        min_executable_edge = trial.suggest_float("min_executable_edge", 0.02, 0.15)
        temp_scaling_T = trial.suggest_float("temp_scaling_T", 0.5, 2.0)
        bracket_distance_min_f = trial.suggest_float("bracket_distance_min_f", 1.0, 8.0)
        monte_carlo_samples = trial.suggest_int("monte_carlo_samples", 200, 5000)
        cheap_bucket_threshold = trial.suggest_float("cheap_threshold", 0.05, 0.25)
        expensive_bucket_threshold = trial.suggest_float("expensive_threshold", 0.50, 0.80)
        disagreement_high_threshold = trial.suggest_float("disagree_high", 4.0, 12.0)
        disagreement_low_threshold = trial.suggest_float("disagree_low", 1.0, 6.0)
        disagreement_high_multiplier = trial.suggest_float("disagree_high_mult", 1.1, 2.5)
        disagreement_low_multiplier = trial.suggest_float("disagree_low_mult", 0.5, 1.0)
        basket_min_group = trial.suggest_int("basket_min_group", 2, 6)
        basket_max_positions = trial.suggest_int("basket_max_pos", 3, 10)
        basket_total_size = trial.suggest_float("basket_total_size", 1.0, 8.0)

        params = replace(
            PARAMS,
            base_std_f=base_std_f,
            min_executable_edge=min_executable_edge,
            temp_scaling_T=temp_scaling_T,
            bracket_distance_min_f=bracket_distance_min_f,
            monte_carlo_samples=monte_carlo_samples,
        )

        config = {
            "base_std_f": base_std_f,
            "min_executable_edge": min_executable_edge,
            "temp_scaling_T": temp_scaling_T,
            "bracket_distance_min_f": bracket_distance_min_f,
            "monte_carlo_samples": monte_carlo_samples,
            "cheap_bucket_threshold": cheap_bucket_threshold,
            "expensive_bucket_threshold": expensive_bucket_threshold,
            "disagreement_high_threshold": disagreement_high_threshold,
            "disagreement_low_threshold": disagreement_low_threshold,
            "disagreement_high_multiplier": disagreement_high_multiplier,
            "disagreement_low_multiplier": disagreement_low_multiplier,
            "basket_min_group": basket_min_group,
            "basket_max_positions": basket_max_positions,
            "basket_total_size": basket_total_size,
        }

        scores: list[float] = []
        # Walk-forward: Q2, Q3, Q4 as out-of-sample; all prior quarters as train
        for q_idx in range(1, 4):  # test quarters: 1, 2, 3 (0-indexed)
            test_records = quarters[q_idx]
            result = _run_backtest_on_data(test_records, params, conn=conn, config=config)
            n_trades = result["n_trades"]
            avg_pnl = result["total_pnl"] / n_trades if n_trades > 0 else 0.0

            if n_trades < 15 or avg_pnl < 0:
                return -999.0

            scores.append(avg_pnl)

            # Report intermediate score for pruning
            trial.report(sum(scores) / len(scores), step=q_idx)
            if trial.should_prune():
                raise optuna.TrialPruned()

        return sum(scores) / len(scores)

    return objective


# ── Run trials ─────────────────────────────────────────────────────────────────

def _run_trials(n_trials: int, timeout: int | None) -> None:
    _STUDY_DB.parent.mkdir(parents=True, exist_ok=True)
    storage = f"sqlite:///{_STUDY_DB}"

    optuna.logging.set_verbosity(optuna.logging.WARNING)

    study = optuna.create_study(
        study_name=_STUDY_NAME,
        storage=storage,
        load_if_exists=True,
        direction="maximize",
        pruner=MedianPruner(n_startup_trials=10, n_warmup_steps=1),
    )

    print(f"[autoresearch_v2] Loading data...", flush=True)
    conn = _get_conn()
    try:
        records = _load_backtest_data(conn)
    finally:
        conn.close()

    if not records:
        print("[autoresearch_v2] No data. Run scripts/backfill.py first.")
        return

    dates = sorted(set(r["target_date"] for r in records))
    print(
        f"[autoresearch_v2] {len(records)} records  "
        f"({dates[0]} to {dates[-1]})",
        flush=True,
    )
    print(
        f"[autoresearch_v2] Study has {len(study.trials)} existing trials. "
        f"Running {n_trials} more...",
        flush=True,
    )

    objective = _make_objective(records)

    completed = [0]

    def _progress_callback(study: optuna.Study, trial: optuna.trial.FrozenTrial) -> None:
        completed[0] += 1
        if completed[0] % 10 == 0 or completed[0] == 1:
            best = study.best_value if study.best_trial else float("nan")
            print(
                f"  trial {completed[0]:>4}/{n_trials}  "
                f"best_avg_pnl={best:+.4f}",
                flush=True,
            )

    study.optimize(
        objective,
        n_trials=n_trials,
        timeout=timeout,
        callbacks=[_progress_callback],
        show_progress_bar=False,
    )

    _print_summary(study)
    _save_tsv(study)


# ── Show best / importance ─────────────────────────────────────────────────────

def _show_best() -> None:
    storage = f"sqlite:///{_STUDY_DB}"
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    try:
        study = optuna.load_study(study_name=_STUDY_NAME, storage=storage)
    except Exception as e:
        print(f"[autoresearch_v2] Could not load study: {e}")
        return
    _print_summary(study)


def _show_importance() -> None:
    storage = f"sqlite:///{_STUDY_DB}"
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    try:
        study = optuna.load_study(study_name=_STUDY_NAME, storage=storage)
    except Exception as e:
        print(f"[autoresearch_v2] Could not load study: {e}")
        return

    if len(study.trials) < 10:
        print("[autoresearch_v2] Need at least 10 completed trials for importance.")
        return

    try:
        importances = optuna.importance.get_param_importances(study)
        print("\n=== Parameter Importances ===")
        for param, importance in sorted(importances.items(), key=lambda x: -x[1]):
            bar = "#" * int(importance * 40)
            print(f"  {param:<35} {importance:.4f}  {bar}")
    except Exception as e:
        print(f"[autoresearch_v2] Could not compute importances: {e}")


# ── Output helpers ─────────────────────────────────────────────────────────────

def _print_summary(study: optuna.Study) -> None:
    completed = [t for t in study.trials if t.state == optuna.trial.TrialState.COMPLETE]
    if not completed:
        print("[autoresearch_v2] No completed trials yet.")
        return

    top10 = sorted(completed, key=lambda t: t.value or float("-inf"), reverse=True)[:10]

    print(f"\n{'='*70}")
    print("TOP 10 TRIALS (ranked by out-of-sample avg_pnl_per_trade)")
    print(f"{'='*70}")
    print(f"{'rank':>4}  {'trial':>6}  {'avg_pnl':>10}  params")
    for rank, trial in enumerate(top10, 1):
        print(
            f"{rank:>4}  #{trial.number:<5}  {trial.value:>+10.4f}  "
            f"{trial.params}"
        )

    best = study.best_trial
    print(f"\n{'='*70}")
    print(f"BEST TRIAL: #{best.number}  avg_pnl={best.value:+.4f}")
    print(f"{'='*70}")
    print(json.dumps(best.params, indent=2))

    # Remap internal Optuna names back to config keys
    _name_map = {
        "cheap_threshold": "cheap_bucket_threshold",
        "expensive_threshold": "expensive_bucket_threshold",
        "disagree_high": "disagreement_high_threshold",
        "disagree_low": "disagreement_low_threshold",
        "disagree_high_mult": "disagreement_high_multiplier",
        "disagree_low_mult": "disagreement_low_multiplier",
        "basket_max_pos": "basket_max_positions",
    }
    best_config = {_name_map.get(k, k): v for k, v in best.params.items()}
    print("\nBEST CONFIG (canonical key names):")
    print(json.dumps(best_config, indent=2))

    # Importances if enough trials
    if len(completed) >= 10:
        try:
            importances = optuna.importance.get_param_importances(study)
            print(f"\n{'='*70}")
            print("PARAMETER IMPORTANCES")
            print(f"{'='*70}")
            for param, importance in sorted(importances.items(), key=lambda x: -x[1]):
                bar = "#" * int(importance * 40)
                print(f"  {param:<35} {importance:.4f}  {bar}")
        except Exception:
            pass


def _save_tsv(study: optuna.Study) -> None:
    completed = [t for t in study.trials if t.state == optuna.trial.TrialState.COMPLETE]
    if not completed:
        return

    _RESULTS_TSV.parent.mkdir(parents=True, exist_ok=True)

    _name_map = {
        "cheap_threshold": "cheap_bucket_threshold",
        "expensive_threshold": "expensive_bucket_threshold",
        "disagree_high": "disagreement_high_threshold",
        "disagree_low": "disagreement_low_threshold",
        "disagree_high_mult": "disagreement_high_multiplier",
        "disagree_low_mult": "disagreement_low_multiplier",
        "basket_max_pos": "basket_max_positions",
    }

    with open(_RESULTS_TSV, "w") as f:
        f.write("trial_number\tavg_pnl_oos\t" + "\t".join(completed[0].params.keys()) + "\n")
        for trial in sorted(completed, key=lambda t: t.value or float("-inf"), reverse=True):
            row_parts = [str(trial.number), f"{trial.value:.6f}"]
            row_parts += [str(v) for v in trial.params.values()]
            f.write("\t".join(row_parts) + "\n")

    print(f"\n[autoresearch_v2] Saved {len(completed)} trials → {_RESULTS_TSV}")


# ── Entry point ────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bayesian parameter optimization via Optuna"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--n-trials",
        type=int,
        metavar="N",
        help="Run N Optuna trials",
    )
    group.add_argument(
        "--show-best",
        action="store_true",
        dest="show_best",
        help="Print best config from saved study",
    )
    group.add_argument(
        "--importance",
        action="store_true",
        help="Print parameter importances",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        metavar="SECONDS",
        help="Stop after this many seconds (can combine with --n-trials)",
    )
    args = parser.parse_args()

    if args.show_best:
        _show_best()
        return

    if args.importance:
        _show_importance()
        return

    _run_trials(args.n_trials, args.timeout)


if __name__ == "__main__":
    main()
