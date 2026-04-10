"""
Honest mark-to-market accounting that respects exit costs.

The "raw mark MTM" (current_price - entry_price) overstates profitability because
it ignores the cost of actually exiting the position. The "net liquidation MTM"
uses execution.orderbook.get_exit_price to estimate what you would actually receive
if you tried to close the position right now.

Both numbers are useful for different things and should be displayed side by side,
labeled clearly. Net liquidation is the honest one for profitability decisions.

SINGLE-SOURCE-OF-TRUTH RULE (enforced by tests/test_truth_layer.py):
All open-position PnL and equity-decomposition calculations MUST go through this
module. Inline `current_price - entry_price` arithmetic in any dashboard endpoint
or UI component is a bug. Use raw_mark_pnl() for the optimistic mark display and
net_liquidation_pnl() for the honest value.
"""

from typing import Optional

from execution.orderbook import get_exit_price
from shared.params import PARAMS, Params


def raw_mark_pnl(position: dict, current_price: float) -> float:
    """The optimistic mid-market mark PnL. Use for risk monitoring, not profitability."""
    entry_price = float(position.get("entry_price") or 0)
    size_usd = float(position.get("size_usd") or 0)
    side = position.get("side", "YES")
    if entry_price <= 0 or size_usd <= 0:
        return 0.0
    contracts = size_usd / entry_price
    if side == "YES":
        return contracts * (current_price - entry_price)
    else:  # NO
        return contracts * ((1.0 - current_price) - entry_price)


def net_liquidation_pnl(position: dict, current_price: float, params: Optional[Params] = None) -> float:
    """The honest exit-cost-aware PnL. Use for profitability decisions and approvals."""
    params = params or PARAMS
    entry_price = float(position.get("entry_price") or 0)
    size_usd = float(position.get("size_usd") or 0)
    side = position.get("side", "YES")
    exchange = position.get("exchange", "polymarket")
    if entry_price <= 0 or size_usd <= 0:
        return 0.0
    net_exit_value = get_exit_price(current_price, side, params, exchange=exchange)
    contracts = size_usd / entry_price
    return contracts * (net_exit_value - entry_price)
