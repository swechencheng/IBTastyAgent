#!/usr/bin/env python3
"""Buy back a short option that the account does not show because it is netted.

Several strategies share the paper account and IB nets their positions per
contract. A short of one strategy can hide behind another strategy's long: the
account shows nothing, or only the long side, although the short is real. Buying
it back raises the account's net by the planned contracts.

A plan names each contract by conId with the net the account shows now and the
highest acceptable price. Start with a read-only preview. Execution sends one DAY
limit order per contract at the live ask, never above the cap, journals the intent
before the order and the result after, and checks the resulting account net.

IB refuses the buy while any order works the other side of the contract, so a
resting take-profit that sells it must be put on hold first (TastyAgent:
POST /api/trades/{id}/take-profit/suspend). Nothing here reads or changes a ledger.
"""

import argparse
import asyncio
import json
import math
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv
from ib_async import IB, LimitOrder, Option

sys.path.insert(0, str(Path(__file__).resolve().parent))
import close_account_stock_positions as stock
import close_recovered_sandbox_positions as recovered

from tastyagent.settings import load_settings

ORDER_REF_PREFIX = stock.ORDER_REF_PREFIX
OPTION_MULTIPLIER = "100"


@dataclass(frozen=True)
class NettedShort:
    name: str
    symbol: str
    con_id: int
    # Contracts to buy back.
    contracts: int
    # Net position the account shows for the contract now.
    account_net: int
    # Highest acceptable price per share.
    max_debit: float
    evidence: str


def load_plan(path):
    payload = json.loads(path.read_text())
    lots = [NettedShort(**row) for row in payload["shorts"]]
    if not lots:
        raise ValueError("The plan needs at least one short to buy back")
    for lot in lots:
        if (
            type(lot.con_id) is not int
            or type(lot.contracts) is not int
            or lot.contracts < 1
            or type(lot.account_net) is not int
            or not isinstance(lot.max_debit, (int, float))
            or not math.isfinite(lot.max_debit)
            or lot.max_debit <= 0
            or not lot.name
            or not lot.symbol
            or not lot.evidence
        ):
            raise ValueError(f"Invalid quantity, price or evidence for {lot.name}")
    if len({lot.con_id for lot in lots}) != len(lots):
        raise ValueError("The plan must list each contract once")
    valid_until = datetime.fromisoformat(payload["valid_until"])
    if valid_until.tzinfo is None:
        raise ValueError("The plan needs a timezone-aware expiry")
    return lots, valid_until


def check_contract(lot, contract, today):
    """IB must know the conId as the planned, still living US option."""
    if (
        contract.secType != "OPT"
        or contract.currency != "USD"
        or str(contract.multiplier) != OPTION_MULTIPLIER
        or contract.symbol != lot.symbol
    ):
        raise ValueError(f"Contract differs from the plan for {lot.name}")
    expiry = (
        datetime.strptime(contract.lastTradeDateOrContractMonth, "%Y%m%d")
        .replace(tzinfo=UTC)
        .date()
    )
    if expiry < today:
        raise ValueError(f"Expired option in {lot.name}")


def check_account_net(lot, positions):
    """The account must still show the net the plan was written against."""
    held = positions.get(lot.con_id)
    net = held.position if held is not None else 0
    if net != lot.account_net:
        raise ValueError(
            f"Account net for {lot.name} is {net:g}, not the planned {lot.account_net}"
        )


def orders_on_contract(lots, orders, account):
    """Working orders of the account that trade one of the contracts, with their lot.

    An order on the other side makes IB refuse the buy; one on the same side may
    already be buying the short back. A combination IB lists without legs counts
    when it is on the same underlying.
    """
    targets = {lot.con_id: lot for lot in lots}
    by_symbol = {lot.symbol: lot for lot in lots}
    found = []
    for trade in orders:
        if trade.isDone():
            continue
        if trade.order.account and trade.order.account != account:
            continue
        contract = trade.contract
        legs = contract.comboLegs or [] if contract.secType == "BAG" else []
        if contract.secType == "BAG" and not legs:
            if contract.symbol in by_symbol:
                found.append((by_symbol[contract.symbol], trade))
            continue
        for con_id in {contract.conId, *(leg.conId for leg in legs)} & targets.keys():
            found.append((targets[con_id], trade))
    return found


def limit_price(lot, quote):
    """Buy at the ask, which fills at once, unless the ask is above the cap."""
    if quote.ask > lot.max_debit:
        raise ValueError(
            f"Ask ${quote.ask:.2f} for {lot.name} is above its ${lot.max_debit:.2f} cap"
        )
    return quote.ask


def buy_order(account, lot, contract, ref, limit):
    order = LimitOrder(
        "BUY", lot.contracts, limit, tif="DAY", account=account, orderRef=ref
    )
    return contract, order


async def buy_back(ib, account, lot, contract, journal):
    """Journal the intent, submit the buy at a fresh ask, journal the result."""
    quote = (await recovered.leg_quotes(ib, [lot.con_id]))[lot.con_id]
    limit = limit_price(lot, quote)
    ref = f"{ORDER_REF_PREFIX}{uuid4().hex}"
    contract, order = buy_order(account, lot, contract, ref, limit)
    recovered.append_journal(
        journal,
        {
            "intent": ref,
            "short": lot.name,
            "con_id": lot.con_id,
            "action": order.action,
            "contracts": lot.contracts,
            "limit": limit,
            "bid": quote.bid,
            "ask": quote.ask,
        },
    )
    trade = ib.placeOrder(contract, order)
    filled = await recovered.settle(ib, trade, lot.contracts)
    recovered.append_journal(
        journal,
        {
            "result": ref,
            "status": trade.orderStatus.status,
            "filled": filled,
            "avg_fill": trade.orderStatus.avgFillPrice if filled else None,
        },
    )
    return filled


def expected_after(lots, filled):
    """Net the account should show for each contract once its fills are applied."""
    return {
        lot.con_id: lot.account_net + int(filled.get(lot.con_id, 0)) for lot in lots
    }


def describe(found):
    return "; ".join(
        f"order {trade.order.orderId} ({trade.order.orderRef or 'no reference'},"
        f" {trade.order.action}) trades {lot.name}"
        for lot, trade in found
    )


async def qualified(ib, lots):
    contracts = {lot.con_id: Option(conId=lot.con_id, exchange="SMART") for lot in lots}
    await ib.qualifyContractsAsync(*contracts.values())
    return contracts


async def run(args):
    lots, valid_until = load_plan(args.plan)
    if datetime.now(UTC) >= valid_until:
        raise ValueError("Plan expired")
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=True)
    settings = load_settings()
    stock.require_paper_sandbox(settings)
    ib = IB()
    try:
        await ib.connectAsync(
            settings.ibkr_sandbox_host,
            settings.ibkr_sandbox_port,
            clientId=args.client_id,
            readonly=not args.execute,
            timeout=8,
        )
        accounts = ib.managedAccounts()
        if len(accounts) != 1 or not accounts[0].startswith("DU"):
            raise ValueError("Expected exactly one IBKR paper account")
        account = accounts[0]
        contracts = await qualified(ib, lots)
        positions = await stock.account_positions(ib, account)
        today = datetime.now(UTC).date()
        for lot in lots:
            check_contract(lot, contracts[lot.con_id], today)
            check_account_net(lot, positions)
        in_the_way = orders_on_contract(lots, await ib.reqAllOpenOrdersAsync(), account)
        quotes = await recovered.leg_quotes(ib, [lot.con_id for lot in lots])
        for lot in lots:
            quote = quotes[lot.con_id]
            print(
                f"{lot.name}: BUY {lot.contracts}"
                f" {contracts[lot.con_id].localSymbol.strip()}"
                f" | bid ${quote.bid:.2f} ask ${quote.ask:.2f}"
                f" | limit ${limit_price(lot, quote):.2f} (cap ${lot.max_debit:.2f})"
                f" | account net {lot.account_net} -> {lot.account_net + lot.contracts}"
                f" | {lot.evidence}",
                flush=True,
            )
        if in_the_way:
            print(f"In the way: {describe(in_the_way)}", flush=True)
        if not args.execute:
            print("Read-only preview. No orders submitted.")
            return
        if in_the_way:
            raise ValueError(
                "Put the orders that trade these contracts on hold first: "
                + describe(in_the_way)
            )
        filled = {}
        with args.journal.open("x") as journal:
            for lot in lots:
                if datetime.now(UTC) >= valid_until:
                    raise RuntimeError("Plan expired during execution")
                check_account_net(lot, await stock.account_positions(ib, account))
                again = orders_on_contract(
                    [lot], await ib.reqAllOpenOrdersAsync(), account
                )
                if again:
                    raise ValueError("An order appeared in the way: " + describe(again))
                filled[lot.con_id] = await buy_back(
                    ib, account, lot, contracts[lot.con_id], journal
                )
        actual = await stock.account_positions(ib, account)
        expected = expected_after(lots, filled)
        if any(
            (actual[cid].position if cid in actual else 0) != net
            for cid, net in expected.items()
        ):
            raise RuntimeError(
                "Account net after the buy differs from the plan;"
                " reconcile before submitting anything else"
            )
        print("Confirmed fills and checked the resulting account net.")
        incomplete = [
            f"{lot.name}: {lot.contracts - int(filled.get(lot.con_id, 0))} not bought"
            for lot in lots
            if filled.get(lot.con_id, 0) != lot.contracts
        ]
        if incomplete:
            raise SystemExit("Unfilled at the ask: " + "; ".join(incomplete))
    finally:
        ib.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path, help="Verified buy-back plan JSON")
    parser.add_argument(
        "--execute", action="store_true", help="Submit the reviewed paper limit orders"
    )
    parser.add_argument(
        "--journal", type=Path, help="New file for order intents and results"
    )
    parser.add_argument("--client-id", type=int, default=8940)
    args = parser.parse_args()
    if args.execute and args.journal is None:
        parser.error("--execute requires --journal")
    asyncio.run(run(args))
