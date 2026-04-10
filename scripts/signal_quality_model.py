#!/usr/bin/env python3
"""
Experiment 6: Signal Quality Model

Analyzes which features predict profitable trades from the 687-trade backtest log.
Builds a simple linear scoring function and backtests it walk-forward.

Usage:
    python3 scripts/signal_quality_model.py
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


TRADE_LOG_PATH = "data/backtest_trade_log.json"
OUT_PATH = "docs/EXPERIMENT_6_SIGNAL_QUALITY.md"


# ── helpers ───────────────────────────────────────────────────────────────────

def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else float("nan")


def _std(xs: list[float]) -> float:
    if len(xs) < 2:
        return float("nan")
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))


def _corr(xs: list[float], ys: list[float]) -> float:
    """Pearson correlation."""
    if len(xs) < 3:
        return float("nan")
    mx, my = _mean(xs), _mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    denom = math.sqrt(
        sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys)
    )
    return num / denom if denom > 0 else float("nan")


def _sharpe(pnls: list[float]) -> float:
    if len(pnls) < 2:
        return float("nan")
    m = _mean(pnls)
    s = _std(pnls)
    return (m / s * math.sqrt(252)) if s > 0 else float("nan")


def _win_rate(trades: list[dict]) -> float:
    if not trades:
        return float("nan")
    return sum(1 for t in trades if t["won"]) / len(trades)


def _total_pnl(trades: list[dict]) -> float:
    return sum(t["pnl"] for t in trades)


def _least_squares_2(xs: list[float], ys: list[float], zs: list[float], targets: list[float]) -> tuple[float, float, float]:
    """Fit targets = w0 + w1*x + w2*y + w3*z via least squares."""
    # Build normal equations manually
    n = len(targets)
    # Features: [1, x, y, z]
    feats = [[1.0, xs[i], ys[i], zs[i]] for i in range(n)]
    k = 4

    # XtX
    XtX = [[sum(feats[r][i] * feats[r][j] for r in range(n)) for j in range(k)] for i in range(k)]
    # Xty
    Xty = [sum(feats[r][i] * targets[r] for r in range(n)) for i in range(k)]

    # Solve via Gaussian elimination
    aug = [XtX[i][:] + [Xty[i]] for i in range(k)]

    for col in range(k):
        # Pivot
        pivot_row = max(range(col, k), key=lambda r: abs(aug[r][col]))
        aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        if abs(aug[col][col]) < 1e-12:
            continue
        for row in range(k):
            if row != col:
                factor = aug[row][col] / aug[col][col]
                for j in range(k + 1):
                    aug[row][j] -= factor * aug[col][j]

    coeffs = [aug[i][k] / aug[i][i] if abs(aug[i][i]) > 1e-12 else 0.0 for i in range(k)]
    return coeffs[1], coeffs[2], coeffs[3]  # w1, w2, w3 (drop intercept for scoring)


# ── feature extraction ────────────────────────────────────────────────────────

def _extract_features(trades: list[dict]) -> list[dict]:
    """Add derived features to each trade."""
    enriched = []
    for t in trades:
        fv = t["fair_value"]
        fv_extremity = abs(fv - 0.5) * 2  # 0 = 50/50, 1 = 0 or 1
        threshold_distance = abs(t["threshold"] - t["consensus_f"])
        enriched.append({
            **t,
            "fv_extremity": fv_extremity,
            "threshold_distance": threshold_distance,
            "won_int": int(t["won"]),
        })
    return enriched


# ── analysis ─────────────────────────────────────────────────────────────────

def run_analysis(trades: list[dict]) -> dict:
    enriched = _extract_features(trades)
    n = len(enriched)

    print(f"\nLoaded {n} trades")
    print(f"Win rate: {_win_rate(enriched):.1%}")
    print(f"Total PnL: ${_total_pnl(enriched):+.2f}")
    print(f"Sharpe (per-trade): {_sharpe([t['pnl'] for t in enriched]):.3f}")

    # ── 1. Univariate correlations ─────────────────────────────────────────────

    features = [
        ("edge", "edge"),
        ("fv_extremity", "fair_value extremity |fv-0.5|×2"),
        ("threshold_distance", "|threshold - consensus|"),
        ("eff_price", "effective price"),
        ("kelly", "Kelly fraction"),
    ]

    print("\n" + "=" * 60)
    print("UNIVARIATE CORRELATIONS WITH OUTCOME")
    print("=" * 60)
    print(f"{'Feature':<30} {'Corr w/won':>12} {'Corr w/pnl':>12}")
    print("-" * 56)

    corr_results = {}
    wons = [t["won_int"] for t in enriched]
    pnls = [t["pnl"] for t in enriched]

    for feat_key, feat_label in features:
        vals = [t[feat_key] for t in enriched]
        c_won = _corr(vals, wons)
        c_pnl = _corr(vals, pnls)
        corr_results[feat_key] = {"corr_won": round(c_won, 3), "corr_pnl": round(c_pnl, 3)}
        print(f"  {feat_label:<28} {c_won:>+12.3f} {c_pnl:>+12.3f}")

    # ── 2. Edge threshold analysis ─────────────────────────────────────────────

    print("\n" + "=" * 60)
    print("EDGE THRESHOLD ANALYSIS")
    print("=" * 60)
    print(f"{'Min Edge':>10} {'N Trades':>10} {'Win Rate':>10} {'Total PnL':>12} {'Sharpe':>10}")
    print("-" * 56)

    edge_thresholds = [0.0, 0.03, 0.05, 0.07, 0.10, 0.12, 0.15, 0.20]
    edge_threshold_results = []
    for et in edge_thresholds:
        subset = [t for t in enriched if t["edge"] >= et]
        if not subset:
            continue
        wr = _win_rate(subset)
        pnl = _total_pnl(subset)
        sh = _sharpe([t["pnl"] for t in subset])
        edge_threshold_results.append({
            "min_edge": et, "n": len(subset), "win_rate": round(wr, 3),
            "pnl": round(pnl, 2), "sharpe": round(sh, 3) if not math.isnan(sh) else None,
        })
        sh_str = f"{sh:.3f}" if not math.isnan(sh) else "N/A"
        print(f"  {et:>10.2f} {len(subset):>10} {wr:>10.1%} {pnl:>+12.2f} {sh_str:>10}")

    # ── 3. City breakdown ──────────────────────────────────────────────────────

    print("\n" + "=" * 60)
    print("PER-CITY WIN RATE & PNL")
    print("=" * 60)
    print(f"{'City':<6} {'N':>5} {'Win Rate':>10} {'PnL':>12} {'Avg PnL':>10}")
    print("-" * 47)

    cities = sorted(set(t["city"] for t in enriched))
    city_results = {}
    for city in cities:
        subset = [t for t in enriched if t["city"] == city]
        wr = _win_rate(subset)
        pnl = _total_pnl(subset)
        avg = pnl / len(subset)
        city_results[city] = {"n": len(subset), "win_rate": round(wr, 3),
                               "pnl": round(pnl, 2), "avg_pnl": round(avg, 2)}
        print(f"  {city:<4} {len(subset):>5} {wr:>10.1%} {pnl:>+12.2f} {avg:>+10.2f}")

    # ── 4. FV confidence regime analysis ──────────────────────────────────────

    print("\n" + "=" * 60)
    print("CONFIDENCE REGIME: fair_value extremity")
    print("low = 0.55–0.65, medium = 0.65–0.80, high = 0.80–1.00")
    print("=" * 60)

    regimes = [
        ("low (fv 0.50–0.65)", lambda t: t["fv_extremity"] < 0.30),
        ("medium (fv 0.65–0.80)", lambda t: 0.30 <= t["fv_extremity"] < 0.60),
        ("high (fv 0.80–1.00)", lambda t: t["fv_extremity"] >= 0.60),
    ]

    regime_results = {}
    print(f"{'Regime':<25} {'N':>5} {'Win Rate':>10} {'PnL':>12}")
    print("-" * 56)
    for label, fn in regimes:
        subset = [t for t in enriched if fn(t)]
        if not subset:
            continue
        wr = _win_rate(subset)
        pnl = _total_pnl(subset)
        regime_results[label] = {"n": len(subset), "win_rate": round(wr, 3), "pnl": round(pnl, 2)}
        print(f"  {label:<23} {len(subset):>5} {wr:>10.1%} {pnl:>+12.2f}")

    # ── 5. Linear scoring function ────────────────────────────────────────────

    print("\n" + "=" * 60)
    print("LINEAR SCORING FUNCTION (OLS fit to pnl)")
    print("score = w1*edge + w2*fv_extremity + w3*threshold_distance")
    print("=" * 60)

    edges = [t["edge"] for t in enriched]
    fv_exts = [t["fv_extremity"] for t in enriched]
    thresh_dists = [t["threshold_distance"] for t in enriched]
    targets = [t["pnl"] for t in enriched]

    w1, w2, w3 = _least_squares_2(edges, fv_exts, thresh_dists, targets)
    print(f"  w1 (edge):                {w1:+.4f}")
    print(f"  w2 (fv_extremity):        {w2:+.4f}")
    print(f"  w3 (threshold_distance):  {w3:+.4f}")

    # Compute scores
    for t in enriched:
        t["signal_score"] = w1 * t["edge"] + w2 * t["fv_extremity"] + w3 * t["threshold_distance"]

    # ── 6. Walk-forward quality filter backtest ───────────────────────────────

    print("\n" + "=" * 60)
    print("WALK-FORWARD: Does quality filtering improve Sharpe?")
    print("Train on days 1-60, test on days 61-90 (by target_date rank)")
    print("=" * 60)

    # Sort trades by date
    enriched_sorted = sorted(enriched, key=lambda t: t["target_date"])

    # Split by date
    dates = sorted(set(t["target_date"] for t in enriched_sorted))
    n_dates = len(dates)
    split_idx = int(n_dates * 0.67)  # 60/90 ratio
    train_cutoff = dates[split_idx - 1] if split_idx > 0 else dates[0]

    train = [t for t in enriched_sorted if t["target_date"] <= train_cutoff]
    test = [t for t in enriched_sorted if t["target_date"] > train_cutoff]

    print(f"  Train: {len(train)} trades (dates ≤ {train_cutoff})")
    print(f"  Test:  {len(test)} trades (dates > {train_cutoff})")

    wf_results = []
    score_percentiles = [0, 25, 50, 75]

    for pct in score_percentiles:
        if not train:
            continue
        train_scores = sorted(t["signal_score"] for t in train)
        threshold_val = train_scores[int(len(train_scores) * pct / 100)]

        filtered_test = [t for t in test if t["signal_score"] >= threshold_val]
        if not filtered_test:
            continue

        wr = _win_rate(filtered_test)
        pnl = _total_pnl(filtered_test)
        sh = _sharpe([t["pnl"] for t in filtered_test])
        sh_str = f"{sh:.3f}" if not math.isnan(sh) else "N/A"
        wf_results.append({
            "score_percentile": pct, "threshold": round(threshold_val, 4),
            "n_test_trades": len(filtered_test), "win_rate": round(wr, 3),
            "pnl": round(pnl, 2), "sharpe": round(sh, 3) if not math.isnan(sh) else None,
        })
        print(f"  Score ≥ P{pct}: {len(filtered_test):>4} trades, "
              f"WR={wr:.1%}, PnL=${pnl:+.2f}, Sharpe={sh_str}")

    return {
        "n_trades": n,
        "win_rate": round(_win_rate(enriched), 3),
        "total_pnl": round(_total_pnl(enriched), 2),
        "sharpe": round(_sharpe([t["pnl"] for t in enriched]), 3),
        "corr_results": corr_results,
        "edge_threshold_results": edge_threshold_results,
        "city_results": city_results,
        "regime_results": regime_results,
        "scoring_weights": {"w1_edge": round(w1, 4), "w2_fv_extremity": round(w2, 4),
                             "w3_threshold_distance": round(w3, 4)},
        "wf_quality_filter_results": wf_results,
    }


def save_findings(results: dict, out_path: str) -> None:
    lines = []
    lines.append("# Experiment 6: Signal Quality Model\n")
    lines.append(f"**Source:** data/backtest_trade_log.json ({results['n_trades']} trades)  \n")

    lines.append("## Overall Performance\n")
    lines.append(f"- Win rate: **{results['win_rate']:.1%}**")
    lines.append(f"- Total PnL: **${results['total_pnl']:+.2f}**")
    lines.append(f"- Sharpe (per-trade): **{results['sharpe']:.3f}**\n")

    lines.append("## Univariate Correlations\n")
    lines.append("| Feature | Corr w/won | Corr w/pnl |")
    lines.append("|---------|-----------|-----------|")
    feature_labels = {
        "edge": "edge",
        "fv_extremity": "fair_value extremity",
        "threshold_distance": "|threshold - consensus|",
        "eff_price": "effective price",
        "kelly": "Kelly fraction",
    }
    for feat, label in feature_labels.items():
        if feat in results["corr_results"]:
            c = results["corr_results"][feat]
            lines.append(f"| {label} | {c['corr_won']:+.3f} | {c['corr_pnl']:+.3f} |")

    lines.append("\n## Edge Threshold Analysis\n")
    lines.append("| Min Edge | N Trades | Win Rate | Total PnL | Sharpe |")
    lines.append("|----------|---------|---------|-----------|--------|")
    for r in results["edge_threshold_results"]:
        sh = f"{r['sharpe']:.3f}" if r["sharpe"] is not None else "N/A"
        lines.append(f"| {r['min_edge']:.2f} | {r['n']} | {r['win_rate']:.1%} | "
                     f"${r['pnl']:+.2f} | {sh} |")

    lines.append("\n## Per-City Performance\n")
    lines.append("| City | N | Win Rate | PnL | Avg PnL/Trade |")
    lines.append("|------|---|---------|-----|---------------|")
    for city, s in sorted(results["city_results"].items()):
        lines.append(f"| {city} | {s['n']} | {s['win_rate']:.1%} | "
                     f"${s['pnl']:+.2f} | ${s['avg_pnl']:+.2f} |")

    lines.append("\n## FV Confidence Regime\n")
    lines.append("| Regime | N | Win Rate | PnL |")
    lines.append("|--------|---|---------|-----|")
    for regime, s in results["regime_results"].items():
        lines.append(f"| {regime} | {s['n']} | {s['win_rate']:.1%} | ${s['pnl']:+.2f} |")

    lines.append("\n## Linear Scoring Function\n")
    w = results["scoring_weights"]
    lines.append("```python")
    lines.append(f"signal_quality = ({w['w1_edge']:+.4f} * edge")
    lines.append(f"                + ({w['w2_fv_extremity']:+.4f}) * fv_extremity")
    lines.append(f"                + ({w['w3_threshold_distance']:+.4f}) * threshold_distance)")
    lines.append("```\n")
    dominant = max([(abs(w["w1_edge"]), "edge"),
                    (abs(w["w2_fv_extremity"]), "fv_extremity"),
                    (abs(w["w3_threshold_distance"]), "threshold_distance")],
                   key=lambda x: x[0])[1]
    lines.append(f"**Dominant predictor:** {dominant}")

    lines.append("\n## Walk-Forward Quality Filter\n")
    lines.append("| Score Threshold | N Test Trades | Win Rate | PnL | Sharpe |")
    lines.append("|-----------------|--------------|---------|-----|--------|")
    for r in results["wf_quality_filter_results"]:
        sh = f"{r['sharpe']:.3f}" if r["sharpe"] is not None else "N/A"
        lines.append(f"| ≥ P{r['score_percentile']} ({r['threshold']:.4f}) | "
                     f"{r['n_test_trades']} | {r['win_rate']:.1%} | ${r['pnl']:+.2f} | {sh} |")

    lines.append("\n## Recommendations\n")
    best_et = max(results["edge_threshold_results"],
                  key=lambda r: r["sharpe"] if r["sharpe"] is not None else -999)
    lines.append(f"- Optimal edge threshold: `min_executable_edge = {best_et['min_edge']:.2f}` "
                 f"(Sharpe {best_et['sharpe']}, {best_et['n']} trades, WR {best_et['win_rate']:.1%})")

    # Identify weak cities (win_rate < 60%)
    weak_cities = [c for c, s in results["city_results"].items() if s["win_rate"] < 0.60]
    strong_cities = [c for c, s in results["city_results"].items() if s["win_rate"] >= 0.80]
    if weak_cities:
        lines.append(f"- Weak cities (WR < 60%): {', '.join(weak_cities)}")
    if strong_cities:
        lines.append(f"- Strong cities (WR ≥ 80%): {', '.join(strong_cities)}")

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\nFindings saved to {out_path}")


def main() -> None:
    with open(TRADE_LOG_PATH) as f:
        trades = json.load(f)

    results = run_analysis(trades)
    save_findings(results, OUT_PATH)


if __name__ == "__main__":
    main()
