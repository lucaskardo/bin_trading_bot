"""Tests for shared/portfolio.py mark-to-market calculations."""
import pytest
from shared.portfolio import compute_portfolio_value, compute_mtm_portfolio_value


class TestComputeMtmPortfolioValue:
    def test_no_positions(self):
        """With no positions, MTM equals bankroll."""
        assert compute_mtm_portfolio_value(1000.0, []) == pytest.approx(1000.0)

    def test_yes_position_gained(self):
        """YES position that gained: mtm > cost basis."""
        pos = {"side": "YES", "size_usd": 100.0, "entry_price": 0.40, "current_price": 0.60}
        # contracts = 100/0.40 = 250; mtm = 250 * 0.60 = 150
        result = compute_mtm_portfolio_value(0.0, [pos])
        assert result == pytest.approx(150.0)

    def test_yes_position_lost(self):
        """YES position that lost value: mtm < cost basis."""
        pos = {"side": "YES", "size_usd": 100.0, "entry_price": 0.60, "current_price": 0.30}
        # contracts = 100/0.60 ≈ 166.67; mtm = 166.67 * 0.30 ≈ 50
        result = compute_mtm_portfolio_value(0.0, [pos])
        assert result == pytest.approx(50.0, rel=0.01)

    def test_no_position_mtm(self):
        """NO position: mtm uses (1 - current_price)."""
        pos = {"side": "NO", "size_usd": 100.0, "entry_price": 0.40, "current_price": 0.20}
        # contracts = 100/0.40 = 250; NO contracts worth (1-0.20)=0.80 each; mtm = 250 * 0.80 = 200
        result = compute_mtm_portfolio_value(0.0, [pos])
        assert result == pytest.approx(200.0)

    def test_fallback_on_missing_prices(self):
        """Positions with missing entry_price fall back to cost basis."""
        pos = {"side": "YES", "size_usd": 100.0, "entry_price": None, "current_price": 0.60}
        result = compute_mtm_portfolio_value(500.0, [pos])
        assert result == pytest.approx(600.0)  # 500 bankroll + 100 cost basis

    def test_bankroll_added(self):
        """MTM total includes bankroll."""
        pos = {"side": "YES", "size_usd": 50.0, "entry_price": 0.50, "current_price": 0.50}
        # contracts = 100; mtm = 100 * 0.50 = 50 (unchanged)
        result = compute_mtm_portfolio_value(200.0, [pos])
        assert result == pytest.approx(250.0)

    def test_mtm_non_negative(self):
        """MTM per position is clamped to zero (can't go negative)."""
        # Pathological: entry_price very high, current_price near zero
        pos = {"side": "YES", "size_usd": 100.0, "entry_price": 0.99, "current_price": 0.01}
        result = compute_mtm_portfolio_value(0.0, [pos])
        assert result >= 0.0

    def test_mtm_vs_cost_basis_in_profit(self):
        """MTM > cost basis when positions are in profit."""
        pos = {"side": "YES", "size_usd": 100.0, "entry_price": 0.30, "current_price": 0.70}
        mtm = compute_mtm_portfolio_value(0.0, [pos])
        cost = compute_portfolio_value(0.0, [pos])
        assert mtm > cost
