"""Which way an order trades each option contract, and which working orders oppose it.

IB refuses an order on the opposite side of an option contract that already has a
working order in the same account (error 201). The rule holds across API clients
and for the legs of a combination, so two lots that hold one contract in opposite
directions can never rest their exits at the same time.
"""

from __future__ import annotations

from collections.abc import Iterable

from ib_async import Contract
from ib_async import Trade as BrokerTrade

OPTION_ORDER_TYPES = frozenset({"BAG", "OPT", "FOP"})


def leg_sides(contract: Contract, action: str) -> dict[int, bool]:
    """Map each conId to True when an order with this action buys it.

    IB reads every leg of a combination relative to the direction of the order.
    """
    if action not in ("BUY", "SELL"):
        raise ValueError(f"Unknown order direction {action!r}")
    buys = action == "BUY"
    if contract.secType == "BAG":
        return {
            leg.conId: (leg.action == "BUY") == buys for leg in contract.comboLegs or ()
        }
    return {contract.conId: buys}


def opposing_orders(
    working: Iterable[BrokerTrade], sides: dict[int, bool], account: str
) -> list[BrokerTrade]:
    """Working orders of the account that trade one of these contracts the other way.

    An order IB cannot describe (a combination without legs, an unknown direction)
    is not reported: IB itself decides whether it conflicts.
    """
    found = []
    for broker_trade in working:
        order, contract = broker_trade.order, broker_trade.contract
        if order.account and account and order.account != account:
            continue
        if contract.secType not in OPTION_ORDER_TYPES:
            continue
        try:
            theirs = leg_sides(contract, order.action)
        except ValueError:
            continue
        if any(sides[cid] != theirs[cid] for cid in sides.keys() & theirs.keys()):
            found.append(broker_trade)
    return found
