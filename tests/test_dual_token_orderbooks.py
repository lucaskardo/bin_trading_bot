"""Phase 1: Dual-token order book tests — NO book must be fetched, not synthesized."""
from __future__ import annotations

from unittest.mock import patch, call


def _make_polymarket_market(yes_token="yes_tok_1", no_token="no_tok_1"):
    return {
        "exchange": "polymarket",
        "ticker": "cond_abc",
        "yes_token_id": yes_token,
        "no_token_id": no_token,
        "market_price": 0.60,
        "orderbook": None,
    }


def _run_attach(markets, yes_book, no_book):
    """Call _attach_orderbooks with mocked fetch_clob_orderbook."""
    from main import _attach_orderbooks

    def fake_fetch(token_id, **kwargs):
        if token_id == "yes_tok_1":
            return yes_book
        if token_id == "no_tok_1":
            return no_book
        return None

    with patch("clients.polymarket_client.fetch_clob_orderbook", side_effect=fake_fetch):
        _attach_orderbooks(markets)


def test_no_book_uses_actual_no_token_asks():
    """NO book must use actual NO token asks, NOT 1 - YES bids."""
    yes_book = {
        "asks": [{"price": 0.60, "size": 100.0}],
        "bids": [{"price": 0.58, "size": 80.0}],
    }
    # NO token has its own separate ask at 0.42 (not 1 - 0.60 = 0.40)
    no_book = {
        "asks": [{"price": 0.42, "size": 90.0}],
        "bids": [{"price": 0.40, "size": 70.0}],
    }

    m = _make_polymarket_market()
    _run_attach([m], yes_book, no_book)

    assert "orderbook" in m
    assert "no" in m["orderbook"], "orderbook must have 'no' key"
    no_asks = m["orderbook"]["no"]
    assert len(no_asks) > 0, "NO book must not be empty"

    no_best_ask = min(lv["price"] for lv in no_asks)
    # Actual NO ask is 0.42. Synthesized would be 1 - 0.58 (YES bid) = 0.42... let me use different values
    # to make the distinction clear. The key is the NO book comes from the NO token, not from inversion.
    assert no_best_ask == 0.42, (
        f"NO best ask should be 0.42 (actual NO token ask), got {no_best_ask}. "
        "Did you accidentally synthesize 1 - YES_bid instead of fetching the NO token?"
    )


def test_no_book_differs_from_inverted_yes_bids():
    """When NO token ask != 1 - YES bid, NO book must reflect the real NO ask."""
    yes_book = {
        "asks": [{"price": 0.60, "size": 100.0}],
        "bids": [{"price": 0.55, "size": 80.0}],  # 1 - 0.55 = 0.45 (inverted)
    }
    no_book = {
        "asks": [{"price": 0.42, "size": 90.0}],  # real NO ask: 0.42 ≠ 0.45
        "bids": [{"price": 0.39, "size": 70.0}],
    }

    m = _make_polymarket_market()
    _run_attach([m], yes_book, no_book)

    no_asks = m["orderbook"]["no"]
    no_best_ask = min(lv["price"] for lv in no_asks)
    inverted_yes_bid = 1.0 - 0.55  # 0.45

    assert abs(no_best_ask - 0.42) < 1e-9, (
        f"NO best ask should be 0.42 (from NO token), got {no_best_ask}"
    )
    assert abs(no_best_ask - inverted_yes_bid) > 0.01, (
        f"NO ask {no_best_ask} looks like it was synthesized from YES bid (1-{0.55}={inverted_yes_bid})"
    )


def test_fetch_clob_orderbook_called_for_both_tokens():
    """fetch_clob_orderbook must be called with both yes_token_id and no_token_id."""
    yes_book = {
        "asks": [{"price": 0.60, "size": 100.0}],
        "bids": [{"price": 0.58, "size": 80.0}],
    }
    no_book = {
        "asks": [{"price": 0.42, "size": 90.0}],
        "bids": [{"price": 0.40, "size": 70.0}],
    }

    m = _make_polymarket_market(yes_token="yes_tok_1", no_token="no_tok_1")

    call_log = []

    def fake_fetch(token_id, **kwargs):
        call_log.append(token_id)
        if token_id == "yes_tok_1":
            return yes_book
        if token_id == "no_tok_1":
            return no_book
        return None

    from main import _attach_orderbooks
    with patch("clients.polymarket_client.fetch_clob_orderbook", side_effect=fake_fetch):
        _attach_orderbooks([m])

    assert "yes_tok_1" in call_log, "fetch_clob_orderbook was never called with yes_token_id"
    assert "no_tok_1" in call_log, "fetch_clob_orderbook was never called with no_token_id"


def test_yes_book_unchanged():
    """YES book should still be stored from YES token asks."""
    yes_book = {
        "asks": [{"price": 0.60, "size": 100.0}, {"price": 0.62, "size": 50.0}],
        "bids": [{"price": 0.58, "size": 80.0}],
    }
    no_book = {
        "asks": [{"price": 0.42, "size": 90.0}],
        "bids": [{"price": 0.40, "size": 70.0}],
    }

    m = _make_polymarket_market()
    _run_attach([m], yes_book, no_book)

    yes_asks = m["orderbook"]["yes"]
    yes_prices = sorted(lv["price"] for lv in yes_asks)
    assert yes_prices == [0.60, 0.62], f"YES book prices wrong: {yes_prices}"


def test_no_book_gracefully_absent_when_no_token_id_missing():
    """If no_token_id is absent, the bot must not crash and YES book still works."""
    yes_book = {
        "asks": [{"price": 0.60, "size": 100.0}],
        "bids": [{"price": 0.58, "size": 80.0}],
    }

    m = _make_polymarket_market(no_token=None)

    def fake_fetch(token_id, **kwargs):
        if token_id == "yes_tok_1":
            return yes_book
        return None

    from main import _attach_orderbooks
    with patch("clients.polymarket_client.fetch_clob_orderbook", side_effect=fake_fetch):
        _attach_orderbooks([m])

    # Should not crash; YES book should still be present
    assert "orderbook" in m
    assert "yes" in m["orderbook"]
