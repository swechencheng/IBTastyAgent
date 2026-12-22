#!/usr/bin/env python3
"""Close explicitly documented paper stock positions, such as shares left by assignment.

A plan names each position by conId with the signed share count observed in the
account and the worst acceptable price. Start with a read-only preview. Execution
sends one DAY limit order per position, priced just through the live quote and never
beyond the worst price, journals the intent before the order and the result after,
and checks the resulting account quantities. Nothing here reads or changes a ledger.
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
from ib_async import IB, LimitOrder, Stock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import close_recovered_sandbox_positions as recovered

from tastyagent.config import TradingMode
from tastyagent.settings import load_settings

POLL_SECONDS = recovered.POLL_SECONDS
QUOTE_TIMEOUT_SECONDS = recovered.QUOTE_TIMEOUT_SECONDS
# How far through the quote the limit sits, so the order is marketable.
SLIPPAGE = 0.003
CENTS = 100
ORDER_REF_PREFIX = "AccountCleanup_"


@dataclass(frozen=True)
class StockLot:
    name: str
    symbol: str
    con_id: int
    # Signed quantity held: positive is long (closed by selling), negative is short.
    shares: int
    # Lowest acceptable sale price, or highest acceptable purchase price.
    worst_price: float
    evidence: str


def load_plan(path):
    payload = json.loads(path.read_text())
    lots = [StockLot(**row) for row in payload["positions"]]
    if not lots:
        raise ValueError("The plan needs at least one stock position")
    for lot in lots:
        if (
            type(lot.con_id) is not int
            or type(lot.shares) is not int
            or lot.shares == 0
            or not isinstance(lot.worst_price, (int, float))
            or not math.isfinite(lot.worst_price)
            or lot.worst_price <= 0
            or not lot.name
            or not lot.symbol
            or not lot.evidence
        ):
            raise ValueError(f"Invalid quantity, price or evidence for {lot.name}")
    if len({lot.con_id for lot in lots}) != len(lots):
        raise ValueError("The plan must list each stock once")
    valid_until = datetime.fromisoformat(payload["valid_until"])
    if valid_until.tzinfo is None:
        raise ValueError("The plan needs a timezone-aware expiry")
    return lots, valid_until


def closing_action(lot):
    return "SELL" if lot.shares > 0 else "BUY"


def check_position(lot, positions):
    """The account must hold exactly the planned quantity of the planned US stock."""
    position = positions.get(lot.con_id)
    if position is None or position.position != lot.shares:
        raise ValueError(f"Position changed or is missing for {lot.name}")
    contract = position.contract
    if (
        contract.secType != "STK"
        or contract.currency != "USD"
        or contract.symbol != lot.symbol
    ):
        raise ValueError(f"Contract differs from the plan for {lot.name}")


def check_no_working_orders(lots, orders, account):
    """Another order on the same stock could trade the shares this close counts on."""
    targets = {lot.con_id: lot for lot in lots}
    for trade in orders:
        if trade.isDone():
            continue
        if trade.order.account and trade.order.account != account:
            continue
        contract = trade.contract
        con_ids = {contract.conId, *(leg.conId for leg in contract.comboLegs or [])}
        for con_id in con_ids & targets.keys():
            raise ValueError(
                f"A working order already exists on {targets[con_id].name}"
            )


def limit_price(lot, quote):
    """A marketable limit just through the quote, bounded by the worst price."""
    if closing_action(lot) == "SELL":
        if quote.bid < lot.worst_price:
            raise ValueError(
                f"Bid ${quote.bid:.2f} for {lot.name} is below its"
                f" ${lot.worst_price:.2f} worst price"
            )
        through = math.floor(quote.bid * (1 - SLIPPAGE) * CENTS) / CENTS
        return max(lot.worst_price, through)
    if quote.ask > lot.worst_price:
        raise ValueError(
            f"Ask ${quote.ask:.2f} for {lot.name} is above its"
            f" ${lot.worst_price:.2f} worst price"
        )
    through = math.ceil(quote.ask * (1 + SLIPPAGE) * CENTS) / CENTS
    return min(lot.worst_price, through)


def close_order(account, lot, position, ref, limit):
    held = position.contract
    contract = Stock(
        held.symbol,
        "SMART",
        "USD",
        conId=lot.con_id,
        primaryExchange=getattr(held, "primaryExchange", "") or "",
    )
    order = LimitOrder(
        closing_action(lot),
        abs(lot.shares),
        limit,
        tif="DAY",
        account=account,
        orderRef=ref,
    )
    return contract, order


async def stock_quotes(ib, lots):
    """Bid and ask per stock. Refuses one-sided quotes and quotes IB reports as delayed."""
    ib.reqMarketDataType(recovered.DELAYED_FALLBACK)
    contracts = [
        Stock(conId=lot.con_id, exchange="SMART", currency="USD") for lot in lots
    ]
    await ib.qualifyContractsAsync(*contracts)
    tickers = {c.conId: ib.reqMktData(c, "", False, False) for c in contracts}
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + QUOTE_TIMEOUT_SECONDS
        while not all(recovered._two_sided(t) for t in tickers.values()):
            if loop.time() >= deadline:
                raise RuntimeError("No two-sided quote for every stock; not closing")
            await asyncio.sleep(POLL_SECONDS)
    finally:
        for contract in contracts:
            ib.cancelMktData(contract)
    if any(t.marketDataType != recovered.REAL_TIME for t in tickers.values()):
        raise RuntimeError("IB reports delayed stock quotes; closing needs live quotes")
    return {cid: recovered.Quote(t.bid, t.ask) for cid, t in tickers.items()}


async def close_lot(ib, account, lot, position, journal):
    """Journal the intent, submit the close at a fresh quote, journal the result."""
    quote = (await stock_quotes(ib, [lot]))[lot.con_id]
    limit = limit_price(lot, quote)
    ref = f"{ORDER_REF_PREFIX}{uuid4().hex}"
    contract, order = close_order(account, lot, position, ref, limit)
    recovered.append_journal(
        journal,
        {
            "intent": ref,
            "position": lot.name,
            "con_id": lot.con_id,
            "action": order.action,
            "shares": abs(lot.shares),
            "limit": limit,
            "bid": quote.bid,
            "ask": quote.ask,
        },
    )
    trade = ib.placeOrder(contract, order)
    filled = await recovered.settle(ib, trade, abs(lot.shares))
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
    """Signed account quantity each stock should show once its fills are applied."""
    return {
        lot.con_id: lot.shares
        - int(math.copysign(filled.get(lot.con_id, 0), lot.shares))
        for lot in lots
    }


async def account_positions(ib, account):
    return {
        p.contract.conId: p
        for p in await ib.reqPositionsAsync()
        if p.account == account
    }


def require_paper_sandbox(settings):
    if settings.mode is not TradingMode.SANDBOX or (
        settings.ibkr_sandbox_host,
        settings.ibkr_sandbox_port,
    ) == (settings.ibkr_live_host, settings.ibkr_live_port):
        raise ValueError("Closing requires a separate paper gateway and sandbox mode")


async def run(args):
    lots, valid_until = load_plan(args.plan)
    if datetime.now(UTC) >= valid_until:
        raise ValueError("Plan expired")
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=True)
    settings = load_settings()
    require_paper_sandbox(settings)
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
        positions = await account_positions(ib, account)
        for lot in lots:
            check_position(lot, positions)
        check_no_working_orders(lots, await ib.reqAllOpenOrdersAsync(), account)
        quotes = await stock_quotes(ib, lots)
        for lot in lots:
            quote = quotes[lot.con_id]
            print(
                f"{lot.name}: {closing_action(lot)} {abs(lot.shares)} {lot.symbol}"
                f" | bid ${quote.bid:.2f} ask ${quote.ask:.2f}"
                f" | limit ${limit_price(lot, quote):.2f}"
                f" (worst ${lot.worst_price:.2f}) | {lot.evidence}",
                flush=True,
            )
        if not args.execute:
            print("Read-only preview. No orders submitted.")
            return
        filled = {}
        with args.journal.open("x") as journal:
            for lot in lots:
                if datetime.now(UTC) >= valid_until:
                    raise RuntimeError("Plan expired during execution")
                positions = await account_positions(ib, account)
                check_position(lot, positions)
                check_no_working_orders(
                    [lot], await ib.reqAllOpenOrdersAsync(), account
                )
                filled[lot.con_id] = await close_lot(
                    ib, account, lot, positions[lot.con_id], journal
                )
        actual = await account_positions(ib, account)
        expected = expected_after(lots, filled)
        if any(
            (actual[cid].position if cid in actual else 0) != quantity
            for cid, quantity in expected.items()
        ):
            raise RuntimeError(
                "Post-close account quantities differ from the plan;"
                " reconcile before submitting anything else"
            )
        print("Confirmed fills and checked resulting account quantities.")
        incomplete = [
            f"{lot.name}: {abs(expected[lot.con_id])} shares remaining"
            for lot in lots
            if expected[lot.con_id] != 0
        ]
        if incomplete:
            raise SystemExit("Unfilled at the planned limits: " + "; ".join(incomplete))
    finally:
        ib.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path, help="Verified stock plan JSON")
    parser.add_argument(
        "--execute", action="store_true", help="Submit the reviewed paper limit orders"
    )
    parser.add_argument(
        "--journal", type=Path, help="New file for order intents and results"
    )
    parser.add_argument("--client-id", type=int, default=8938)
    args = parser.parse_args()
    if args.execute and args.journal is None:
        parser.error("--execute requires --journal")
    asyncio.run(run(args))
