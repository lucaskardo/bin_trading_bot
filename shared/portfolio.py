"""
shared/portfolio.py — Single source of truth for portfolio value calculation.

ALL risk limits MUST use compute_portfolio_value() — never compute inline.
"""
from __future__ import annotations

from typing import Any


def compute_portfolio_value(bankroll: float, open_positions: list[dict[str, Any]]) -> float:
    """Return total portfolio value = remaining cash + committed capital.

    portfolio_value = bankroll + sum(size_usd for open positions)

    Args:
        bankroll:        Remaining cash (DB portfolio.bankroll already deducts committed).
        open_positions:  List of open position dicts (each has 'size_usd').

    Returns:
        Total portfolio value in USD.
    """
    committed = sum(float(p.get("size_usd", 0.0) or 0.0) for p in open_positions)
    return bankroll + committed


def compute_mtm_portfolio_value(bankroll: float, open_positions: list[dict[str, Any]]) -> float:
    """Return mark-to-market portfolio value using current market prices.

    MTM value replaces cost-basis with current tradeable value for each position:
      - YES position: mtm = (size_usd / entry_price) * current_price
      - NO  position: mtm = (size_usd / entry_price) * (1 - current_price)

    Falls back to cost-basis (size_usd) for positions missing price data.

    Args:
        bankroll:        Remaining cash (DB portfolio.bankroll already deducts committed).
        open_positions:  List of open position dicts with size_usd, entry_price,
                         current_price, side fields.

    Returns:
        Mark-to-market total portfolio value in USD.
    """
    mtm_total = 0.0
    for pos in open_positions:
        size_usd = float(pos.get("size_usd", 0.0) or 0.0)
        entry_price = float(pos.get("entry_price") or 0.0)
        current_price = float(pos.get("current_price") or 0.0)
        side = (pos.get("side") or "YES").upper()

        if entry_price > 0 and current_price > 0:
            contracts = size_usd / entry_price
            if side == "YES":
                mtm = contracts * current_price
            else:
                mtm = contracts * (1.0 - current_price)
            mtm_total += max(0.0, mtm)
        else:
            # Missing price data — fall back to cost basis
            mtm_total += size_usd

    return bankroll + mtm_total
