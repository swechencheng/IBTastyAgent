"""One option contract, one direction, for every lot on a shared account.

IB nets positions per contract and refuses orders on both sides of one option
contract (error 201). Two lots that hold a contract in opposite directions hide
each other from the account's net position and can never rest their exits at the
same time, whether both lots are ours or one belongs to another strategy that
trades the same account.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable
from typing import Any

from ..db.models import TradeStatus

logger = logging.getLogger(__name__)

ContractKey = tuple[str, str, str, float]


def _value(field: Any) -> str:
    return str(getattr(field, "value", field))


def contract_key(symbol: str, leg: Any) -> ContractKey:
    """Identity of a leg's contract: symbol, YYYYMMDD expiry, P or C, strike."""
    expiry = leg.expiration
    day = (
        expiry.strftime("%Y%m%d")
        if hasattr(expiry, "strftime")
        else str(expiry).replace("-", "")[:8]
    )
    right = "P" if _value(leg.option_type).lower().startswith("p") else "C"
    return symbol, day, right, round(float(leg.strike), 6)


def _direction(leg: Any) -> int:
    """+1 for a leg that is long the contract, -1 for a short one."""
    return -1 if "sell" in _value(leg.action).lower() else 1


def _name(key: ContractKey) -> str:
    symbol, day, right, strike = key
    return f"{symbol} {day} {strike:g}{right}"


def _account_net(positions: Iterable[Any]) -> Counter[ContractKey]:
    net: Counter[ContractKey] = Counter()
    for held in positions:
        contract = held.contract
        if getattr(contract, "secType", None) != "OPT":
            continue
        key = (
            contract.symbol,
            str(contract.lastTradeDateOrContractMonth)[:8],
            str(contract.right)[:1].upper(),
            round(float(contract.strike), 6),
        )
        net[key] += held.position
    return net


def overlap_violation(
    symbol: str,
    legs: Iterable[Any],
    lots: Iterable[Any],
    *,
    own_id: int | None = None,
    positions: Iterable[Any] | None = None,
) -> str | None:
    """Why these legs must not be opened next to what the account holds, if so.

    ``lots`` are this agent's open and working lots on the account. ``own_id``
    names the lot the legs belong to or replace. A contract that lot already holds
    this way is kept, not opened, and is exempt from both checks below.

    ``positions`` are the account's net positions as IB reports them; with them,
    holdings of other strategies are found as the part our open lots do not
    explain. A snapshot that shows none of the contracts we hold is empty or
    lagging and proves nothing, so it is ignored.

    Holding a contract in the same direction as another lot is allowed here. Whether
    the entry order itself can rest next to that lot's exit is IB's rule about
    working orders, which the placer checks when it submits.
    """
    wanted = {contract_key(symbol, leg): _direction(leg) for leg in legs}
    lots = list(lots)
    kept = {
        contract_key(other.symbol, held)
        for other in lots
        if other.id == own_id and other.status is TradeStatus.OPEN
        for held in other.legs
        if wanted.get(contract_key(other.symbol, held)) == _direction(held)
    }
    opening = {key: way for key, way in wanted.items() if key not in kept}
    for other in lots:
        if other.id == own_id:
            continue
        for held in other.legs:
            key = contract_key(other.symbol, held)
            if key in opening and opening[key] != _direction(held):
                return (
                    f"Lot #{other.id} holds {_name(key)} the other way;"
                    " IB allows one side per option contract"
                )
    if positions is None:
        return None
    ours: Counter[ContractKey] = Counter()
    for other in lots:
        if other.status is not TradeStatus.OPEN:
            continue
        for held in other.legs:
            ours[contract_key(other.symbol, held)] += _direction(held) * int(
                held.quantity
            )
    account = _account_net(positions)
    held_by_us = [key for key, units in ours.items() if units]
    if held_by_us and not any(account[key] for key in held_by_us):
        logger.warning(
            "Account positions show none of the %d contracts our open lots hold;"
            " not inferring other strategies' holdings from them",
            len(held_by_us),
        )
        return None
    for key, direction in opening.items():
        foreign = account[key] - ours[key]
        if foreign and (foreign > 0) != (direction > 0):
            return (
                f"another strategy on this account holds {_name(key)} the other"
                f" way ({foreign:+g}); opening it here would net the two"
            )
    return None
