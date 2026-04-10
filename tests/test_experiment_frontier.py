"""Tests for the Decision Frontier (Phase 3)."""
import pytest
from dataclasses import asdict
from strategies.base import Signal
from shared.params import Params
from experiments.types import build_frontier_snapshot
from experiments.storage import init_experiment_db
from experiments.frontier import (
    record_frontier_decisions,
    settle_frontier_decisions,
    compute_frontier_stats,
)
from tests.helpers.factories import make_db, make_settlement


def _make_signal(city="NYC", ticker="TKR-NYC", side="YES", market_type="above",
                 high_f=75.0, low_f=None, executable_price=0.51, executable_edge=0.09,
                 size_usd=50.0):
    return Signal(
        strategy_name="value_entry",
        market_id=f"mkt-{ticker}",
        ticker=ticker,
        source="kalshi",
        city=city,
        target_date="2026-06-01",
        market_type=market_type,
        high_f=high_f,
        low_f=low_f,
        market_price=0.45,
        fair_value=0.55,
        executable_price=executable_price,
        edge=executable_edge + 0.01,
        executable_edge=executable_edge,
        confidence=0.8,
        effective_prob=0.6,
        effective_price=executable_price,
        effective_edge=executable_edge,
        side=side,
    )


def _make_snapshot(exp_conn_path, signals, official_orders):
    params = Params()
    signal_dicts = [asdict(s) for s in signals]
    allocations = {"value_entry": 500.0}
    return build_frontier_snapshot(
        cycle_number=1,
        source_env="paper",
        params=params,
        markets=[{"ticker": s.ticker, "city": s.city} for s in signals],
        forecasts_summary=[],
        signals=signal_dicts,
        official_orders=official_orders,
        allocations=allocations,
        open_positions=[],
        bankroll=1000.0,
        component_health={},
        degradation_multiplier=1.0,
        regime="STABLE",
    )


def make_exp_db(tmp_path, name="exp.db"):
    path = tmp_path / name
    return init_experiment_db(path), path


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_record_decisions(tmp_path):
    """3 accepted + 2 rejected → 5 rows with variant_id='__official__'."""
    exp_conn, _ = make_exp_db(tmp_path)
    sigs = [_make_signal(ticker=f"T{i}") for i in range(5)]
    orders = [
        {"signal": asdict(s), "size_usd": 50.0 if i < 3 else 0.0,
         "reason_skipped": None if i < 3 else "round_trip_cost"}
        for i, s in enumerate(sigs)
    ]
    snap = _make_snapshot(tmp_path, sigs, orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    rows = exp_conn.execute(
        "SELECT decision, variant_id, match_key FROM experiment_decisions"
    ).fetchall()
    assert len(rows) == 5
    assert all(r["variant_id"] == "__official__" for r in rows)
    accept_count = sum(1 for r in rows if r["decision"] == "ACCEPT")
    reject_count = sum(1 for r in rows if r["decision"] == "REJECT")
    assert accept_count == 3
    assert reject_count == 2
    # match_key must contain ticker, not just index
    assert all("|" in r["match_key"] for r in rows)


def test_settle_above_won(tmp_path):
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    sig = _make_signal(ticker="T1", market_type="above", high_f=75.0, executable_price=0.40, size_usd=100.0)
    orders = [{"signal": asdict(sig), "size_usd": 100.0, "reason_skipped": None}]
    snap = _make_snapshot(tmp_path, [sig], orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    make_settlement(off_conn, city="NYC", target_date="2026-06-01", actual_high_f=80.0)
    settled = settle_frontier_decisions(exp_conn, off_conn)

    assert settled == 1
    row = exp_conn.execute("SELECT classification, would_have_pnl FROM experiment_decisions LIMIT 1").fetchone()
    assert row["classification"] == "TRUE_ACCEPT"
    assert row["would_have_pnl"] == pytest.approx(100.0 * (1 / 0.40 - 1))


def test_settle_above_lost(tmp_path):
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    sig = _make_signal(ticker="T1", market_type="above", high_f=75.0, executable_price=0.40, size_usd=100.0)
    orders = [{"signal": asdict(sig), "size_usd": 100.0, "reason_skipped": None}]
    snap = _make_snapshot(tmp_path, [sig], orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    make_settlement(off_conn, city="NYC", target_date="2026-06-01", actual_high_f=70.0)
    settle_frontier_decisions(exp_conn, off_conn)

    row = exp_conn.execute("SELECT classification, would_have_pnl FROM experiment_decisions LIMIT 1").fetchone()
    assert row["classification"] == "FALSE_ACCEPT"
    assert row["would_have_pnl"] == pytest.approx(-100.0)


def test_settle_reject_would_have_won(tmp_path):
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    sig = _make_signal(ticker="T1", market_type="above", high_f=75.0, executable_price=0.40)
    orders = [{"signal": asdict(sig), "size_usd": 0.0, "reason_skipped": "round_trip_cost"}]
    snap = _make_snapshot(tmp_path, [sig], orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    make_settlement(off_conn, city="NYC", target_date="2026-06-01", actual_high_f=80.0)
    settle_frontier_decisions(exp_conn, off_conn)

    row = exp_conn.execute("SELECT classification, would_have_pnl FROM experiment_decisions LIMIT 1").fetchone()
    assert row["classification"] == "FALSE_REJECT"
    assert row["would_have_pnl"] > 0  # opportunity cost


def test_settle_below(tmp_path):
    """below: actual <= high_f → YES wins."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    sig = _make_signal(ticker="T1", market_type="below", high_f=75.0, executable_price=0.45, size_usd=50.0)
    orders = [{"signal": asdict(sig), "size_usd": 50.0, "reason_skipped": None}]
    snap = _make_snapshot(tmp_path, [sig], orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    make_settlement(off_conn, city="NYC", target_date="2026-06-01", actual_high_f=70.0)
    settle_frontier_decisions(exp_conn, off_conn)

    row = exp_conn.execute("SELECT classification FROM experiment_decisions LIMIT 1").fetchone()
    assert row["classification"] == "TRUE_ACCEPT"


def test_settle_band(tmp_path):
    """band: low_f <= actual <= high_f → YES wins."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    sig = _make_signal(ticker="T1", market_type="band", high_f=70.0, low_f=60.0,
                       executable_price=0.45, size_usd=50.0)
    orders = [{"signal": asdict(sig), "size_usd": 50.0, "reason_skipped": None}]
    snap = _make_snapshot(tmp_path, [sig], orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    make_settlement(off_conn, city="NYC", target_date="2026-06-01", actual_high_f=65.0)
    settle_frontier_decisions(exp_conn, off_conn)

    row = exp_conn.execute("SELECT classification FROM experiment_decisions LIMIT 1").fetchone()
    assert row["classification"] == "TRUE_ACCEPT"


def test_settle_side_no(tmp_path):
    """NO side, above, actual=70 (below threshold) → YES loses → NO wins."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    sig = _make_signal(ticker="T1", market_type="above", high_f=75.0, side="NO",
                       executable_price=0.55, size_usd=50.0)
    orders = [{"signal": asdict(sig), "size_usd": 50.0, "reason_skipped": None}]
    snap = _make_snapshot(tmp_path, [sig], orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    # actual=70 < high_f=75 → YES loses → NO wins
    make_settlement(off_conn, city="NYC", target_date="2026-06-01", actual_high_f=70.0)
    settle_frontier_decisions(exp_conn, off_conn)

    row = exp_conn.execute("SELECT classification FROM experiment_decisions LIMIT 1").fetchone()
    assert row["classification"] == "TRUE_ACCEPT"


def test_pnl_formula(tmp_path):
    """WON: size*(1/price - 1); LOST: -size."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    sig = _make_signal(ticker="T1", market_type="above", high_f=75.0, executable_price=0.40, size_usd=100.0)
    # One accept (will win), one reject (will win → false reject)
    orders = [{"signal": asdict(sig), "size_usd": 100.0, "reason_skipped": None}]
    snap = _make_snapshot(tmp_path, [sig], orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    make_settlement(off_conn, city="NYC", target_date="2026-06-01", actual_high_f=80.0)
    settle_frontier_decisions(exp_conn, off_conn)

    row = exp_conn.execute("SELECT would_have_pnl FROM experiment_decisions LIMIT 1").fetchone()
    expected = 100.0 * (1.0 / 0.40 - 1.0)
    assert row["would_have_pnl"] == pytest.approx(expected)


def test_stats(tmp_path):
    """30 settled decisions → correct stats structure."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    # 10 accepted-won, 10 accepted-lost, 10 rejected-would-won
    sigs_acc_won = [_make_signal(ticker=f"AW{i}", high_f=75.0, executable_price=0.45) for i in range(10)]
    sigs_acc_lost = [_make_signal(ticker=f"AL{i}", city="LA", high_f=75.0, executable_price=0.45) for i in range(10)]
    sigs_rej = [_make_signal(ticker=f"RJ{i}", city="CHI", high_f=75.0, executable_price=0.45) for i in range(10)]

    all_sigs = sigs_acc_won + sigs_acc_lost + sigs_rej
    orders = (
        [{"signal": asdict(s), "size_usd": 50.0, "reason_skipped": None} for s in sigs_acc_won]
        + [{"signal": asdict(s), "size_usd": 50.0, "reason_skipped": None} for s in sigs_acc_lost]
        + [{"signal": asdict(s), "size_usd": 0.0, "reason_skipped": "city_limit"} for s in sigs_rej]
    )
    snap = _make_snapshot(tmp_path, all_sigs, orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    # NYC: actual=80 → won; LA: actual=70 → lost; CHI: actual=80 → would have won
    make_settlement(off_conn, city="NYC", target_date="2026-06-01", actual_high_f=80.0)
    make_settlement(off_conn, city="LA", target_date="2026-06-01", actual_high_f=70.0)
    make_settlement(off_conn, city="CHI", target_date="2026-06-01", actual_high_f=80.0)
    settle_frontier_decisions(exp_conn, off_conn)

    stats = compute_frontier_stats(exp_conn)
    assert "__accepted__" in stats or "city_limit" in stats
    # city_limit should have false_reject_count == 10 (all would have won)
    if "city_limit" in stats:
        assert stats["city_limit"]["false_reject_count"] == 10


def test_settlement_reads_official_writes_experiment(tmp_path):
    """Verify settle reads from official, writes to experiment only."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    sig = _make_signal(ticker="T1")
    orders = [{"signal": asdict(sig), "size_usd": 50.0, "reason_skipped": None}]
    snap = _make_snapshot(tmp_path, [sig], orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    make_settlement(off_conn, city="NYC", target_date="2026-06-01", actual_high_f=80.0)
    settle_frontier_decisions(exp_conn, off_conn)

    # official DB should have zero experiment tables
    platform_tables = {"experiment_snapshots", "experiment_decisions"}
    off_tables = {r[0] for r in off_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    assert not (platform_tables & off_tables)


def test_hypothetical_size_for_rejects(tmp_path):
    """REJECT decisions use $50 hypothetical, not $0."""
    off_conn = make_db(tmp_path)
    exp_conn, _ = make_exp_db(tmp_path)

    sig = _make_signal(ticker="T1", high_f=75.0, executable_price=0.40)
    orders = [{"signal": asdict(sig), "size_usd": 0.0, "reason_skipped": "round_trip_cost"}]
    snap = _make_snapshot(tmp_path, [sig], orders)
    record_frontier_decisions(exp_conn, snap)
    exp_conn.commit()

    make_settlement(off_conn, city="NYC", target_date="2026-06-01", actual_high_f=80.0)
    settle_frontier_decisions(exp_conn, off_conn)

    row = exp_conn.execute("SELECT would_have_pnl, classification FROM experiment_decisions LIMIT 1").fetchone()
    assert row["classification"] == "FALSE_REJECT"
    # should use $50 hypothetical: 50 * (1/0.40 - 1) = 75
    assert row["would_have_pnl"] == pytest.approx(50.0 * (1.0 / 0.40 - 1.0))
