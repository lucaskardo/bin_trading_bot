"""Tests for correct binary-option PnL formula in walk_forward_pnl."""
import pytest
from research.walk_forward import walk_forward_pnl


def _make_trade(outcome, entry_price, size_usd, side="YES"):
    return {
        "outcome": outcome,
        "entry_price": entry_price,
        "size_usd": size_usd,
        "side": side,
    }


class TestWalkForwardPnlFormula:
    """Binary option PnL: contracts = size_usd / entry_price; payout = contracts * $1."""

    def test_yes_won(self):
        # Buy YES at 0.30 for $30 → 100 contracts → win $100, net $70
        trade = _make_trade(outcome=1.0, entry_price=0.30, size_usd=30.0)
        result = walk_forward_pnl({}, [trade])
        assert abs(result - 70.0) < 0.01, f"Expected +$70, got {result}"

    def test_yes_lost(self):
        # Buy YES at 0.30 for $30 → lose the stake
        trade = _make_trade(outcome=0.0, entry_price=0.30, size_usd=30.0)
        result = walk_forward_pnl({}, [trade])
        assert abs(result - (-30.0)) < 0.01, f"Expected -$30, got {result}"

    def test_no_won(self):
        # Buy NO at 0.30 for $30 → outcome=0.0 (below threshold wins NO)
        # contracts = 30 / 0.30 = 100, net = 100 - 30 = $70
        trade = _make_trade(outcome=0.0, entry_price=0.30, size_usd=30.0, side="NO")
        result = walk_forward_pnl({}, [trade])
        assert abs(result - 70.0) < 0.01, f"Expected +$70, got {result}"

    def test_no_lost(self):
        # Buy NO at 0.30 for $30 → outcome=1.0 (above threshold, NO loses)
        trade = _make_trade(outcome=1.0, entry_price=0.30, size_usd=30.0, side="NO")
        result = walk_forward_pnl({}, [trade])
        assert abs(result - (-30.0)) < 0.01, f"Expected -$30, got {result}"

    def test_mixed_portfolio(self):
        # YES WON +70, YES LOST -30, NO WON +70, NO LOST -30 → total $80
        trades = [
            _make_trade(outcome=1.0, entry_price=0.30, size_usd=30.0, side="YES"),
            _make_trade(outcome=0.0, entry_price=0.30, size_usd=30.0, side="YES"),
            _make_trade(outcome=0.0, entry_price=0.30, size_usd=30.0, side="NO"),
            _make_trade(outcome=1.0, entry_price=0.30, size_usd=30.0, side="NO"),
        ]
        result = walk_forward_pnl({}, trades)
        assert abs(result - 80.0) < 0.01, f"Expected $80, got {result}"

    def test_yes_high_price_won(self):
        # Buy YES at 0.90 for $90 → 100 contracts → win $100, net $10
        trade = _make_trade(outcome=1.0, entry_price=0.90, size_usd=90.0)
        result = walk_forward_pnl({}, [trade])
        assert abs(result - 10.0) < 0.01, f"Expected +$10, got {result}"

    def test_skips_missing_fields(self):
        trades = [
            {"outcome": 1.0, "entry_price": 0.30},  # missing size_usd
            {"size_usd": 30.0, "entry_price": 0.30},  # missing outcome
            _make_trade(outcome=1.0, entry_price=0.30, size_usd=30.0),
        ]
        result = walk_forward_pnl({}, trades)
        assert abs(result - 70.0) < 0.01

    def test_empty_log(self):
        assert walk_forward_pnl({}, []) == 0.0
