from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import strategy_router.selector as selector
from shared.params import PARAMS


def _sig(
    *,
    strategy_name="value_entry",
    ticker="t1",
    side="YES",
    executable_price=0.20,
    executable_edge=0.50,
    policy_cap=None,
):
    sig = SimpleNamespace(
        strategy_name=strategy_name,
        ticker=ticker,
        executable_edge=executable_edge,
        confidence=1.0,
        is_shadow=False,
        city="ZZZ",
        target_date="2099-01-01",
        market_type="above",
        side=side,
        executable_price=executable_price,
        effective_price=executable_price,
        market_price=executable_price,
        fair_value=min(0.99, executable_price + executable_edge),
        effective_prob=min(0.99, executable_price + executable_edge),
        source="opportunity_layer",
        supporting_features=(
            {"revision_confirmed": True, "revision_delta_f": 1.25}
            if strategy_name == "revision_momentum"
            else {}
        ),
    )
    if policy_cap is not None:
        setattr(sig, "policy_max_size_usd", policy_cap)
    return sig


def _run(sig, *, open_positions=None, conn=None):
    orders = selector.select_signals(
        [sig],
        allocations={sig.strategy_name: 1000.0},
        open_positions=open_positions or [],
        bankroll=10000.0,
        params=PARAMS,
        paper_mode=True,
        conn=conn,
    )
    assert len(orders) == 1
    return orders[0]


def test_policy_max_size_cap_is_respected(monkeypatch):
    monkeypatch.setattr(selector, "_kelly_size", lambda *args, **kwargs: 50.0)
    monkeypatch.setattr(selector, "estimate_portfolio_var95", lambda *args, **kwargs: 0.0)

    order = _run(_sig(policy_cap=20.0))
    assert order["reason_skipped"] is None
    assert abs(order["size_usd"] - 20.0) < 1e-9


def test_duplicate_open_position_is_blocked(monkeypatch):
    monkeypatch.setattr(selector, "_kelly_size", lambda *args, **kwargs: 50.0)
    monkeypatch.setattr(selector, "estimate_portfolio_var95", lambda *args, **kwargs: 0.0)

    sig = _sig()
    open_positions = [{
        "strategy_name": "value_entry",
        "ticker": "t1",
        "side": "YES",
        "status": "OPENED",
        "size_usd": 10.0,
        "city": "OTHER",
        "target_date": "2099-01-02",
    }]
    order = _run(sig, open_positions=open_positions)
    assert order["reason_skipped"] == "duplicate_open_position"


def test_reentry_cooldown_is_blocked(monkeypatch):
    monkeypatch.setattr(selector, "_kelly_size", lambda *args, **kwargs: 50.0)
    monkeypatch.setattr(selector, "estimate_portfolio_var95", lambda *args, **kwargs: 0.0)

    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE positions (
            strategy_name TEXT,
            ticker TEXT,
            side TEXT,
            closed_at TEXT
        )
    """)
    conn.execute("""
        INSERT INTO positions(strategy_name, ticker, side, closed_at)
        VALUES ('value_entry', 't1', 'YES', datetime('now'))
    """)
    conn.commit()

    order = _run(_sig(), conn=conn)
    assert order["reason_skipped"] == "reentry_cooldown"


def test_duplicate_same_cycle_is_blocked_before_basket_cap(monkeypatch):
    monkeypatch.setattr(selector, "_kelly_size", lambda *args, **kwargs: 50.0)
    monkeypatch.setattr(selector, "estimate_portfolio_var95", lambda *args, **kwargs: 0.0)

    sig1 = _sig()
    sig2 = _sig()

    orders = selector.select_signals(
        [sig1, sig2],
        allocations={sig1.strategy_name: 1000.0},
        open_positions=[],
        bankroll=10000.0,
        params=PARAMS,
        paper_mode=True,
        conn=None,
    )
    assert len(orders) == 2
    assert orders[0]["reason_skipped"] is None
    assert orders[1]["reason_skipped"] == "duplicate_open_position"
