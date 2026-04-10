from __future__ import annotations

from types import SimpleNamespace

import strategy_router.selector as selector
from shared.params import PARAMS


def _sig(
    strategy_name: str,
    side: str,
    executable_price: float,
    executable_edge: float = 0.50,
    supporting_features=None,
):
    return SimpleNamespace(
        strategy_name=strategy_name,
        executable_edge=executable_edge,
        confidence=1.0,
        is_shadow=False,
        city="AUS",
        target_date="2026-04-10",
        market_type="above",
        side=side,
        executable_price=executable_price,
        effective_price=executable_price,
        market_price=executable_price,
        fair_value=min(0.99, executable_price + executable_edge),
        effective_prob=min(0.99, executable_price + executable_edge),
        source="polymarket",
        supporting_features=supporting_features or {},
    )


def _run(monkeypatch, sig):
    monkeypatch.setattr(selector, "_kelly_size", lambda *args, **kwargs: 50.0)
    monkeypatch.setattr(selector, "estimate_portfolio_var95", lambda *args, **kwargs: 0.0)

    orders = selector.select_signals(
        [sig],
        allocations={sig.strategy_name: 1000.0},
        open_positions=[],
        bankroll=10000.0,
        params=PARAMS,
        paper_mode=True,
    )
    assert len(orders) == 1
    return orders[0]


def test_missing_revision_proof_blocks_before_cheap_gate(monkeypatch):
    order = _run(monkeypatch, _sig("revision_momentum", "YES", 0.04, executable_edge=0.50, supporting_features={}))
    assert order["reason_skipped"] == "rm_missing_revision_proof"


def test_revision_momentum_cheap_yes_with_proof_is_blocked(monkeypatch):
    sf = {"revision_confirmed": True, "revision_delta_f": 0.8}
    order = _run(monkeypatch, _sig("revision_momentum", "YES", 0.04, executable_edge=0.50, supporting_features=sf))
    assert order["reason_skipped"] == "rm_cheap_yes_block"


def test_revision_momentum_no_with_proof_not_blocked_by_cheap_gate(monkeypatch):
    sf = {"revision_confirmed": True, "revision_delta_f": -0.8}
    order = _run(monkeypatch, _sig("revision_momentum", "NO", 0.96, executable_edge=0.20, supporting_features=sf))
    assert order["reason_skipped"] not in {"rm_missing_revision_proof", "rm_cheap_yes_block"}


def test_revision_momentum_yes_above_10c_with_proof_not_blocked_by_cheap_gate(monkeypatch):
    sf = {"revision_confirmed": True, "revision_delta_f": 0.8}
    order = _run(monkeypatch, _sig("revision_momentum", "YES", 0.12, executable_edge=0.50, supporting_features=sf))
    assert order["reason_skipped"] not in {"rm_missing_revision_proof", "rm_cheap_yes_block"}
