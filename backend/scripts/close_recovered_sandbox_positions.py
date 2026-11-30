#!/usr/bin/env python3
"""Close explicitly documented paper option lots left behind by a sandbox reset.

A recovery plan supplies exact conIds, the historical signed legs, and the
observed account net per contract. Start with a read-only preview. Execution
uses one limit order per lot and a write-once journal to prevent accidental
resubmission. The plan is independent of the reset database's recycled IDs.

With --walk, a spread's close starts at the live mid of its legs and its limit is
raised in place by IBKR_WALK_STEP every IBKR_WALK_INTERVAL seconds up to the lot's
max_debit, which caps the walk; an unfilled remainder is then cancelled.
"""

import argparse
import asyncio
import json
import math
import os
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv
from ib_async import IB, LimitOrder, Option

from tastyagent.config import TradingMode
from tastyagent.ibkr.orders import build_trade_contract
from tastyagent.ibkr.placer import CANCEL_CONFIRM_TIMEOUT_SECONDS
from tastyagent.settings import load_settings

POLL_SECONDS = 0.25
# How long an order rests at its last price before an unfilled remainder is cancelled.
FILL_WAIT_SECONDS = 25
# IB paper can take tens of seconds to confirm a cancel; wait as long as the app's walk.
CANCEL_WAIT_SECONDS = CANCEL_CONFIRM_TIMEOUT_SECONDS
# Executions can arrive after the Filled status.
EXECUTION_WAIT_SECONDS = 10
QUOTE_TIMEOUT_SECONDS = 10
# Market data type 3 sends real-time quotes where subscribed and delayed ones
# otherwise; IB then reports the type per ticker (1 = real-time).
DELAYED_FALLBACK = 3
REAL_TIME = 1


@dataclass(frozen=True)
class Lot:
    name: str
    symbol: str
    contracts: int
    legs: dict[int, int]
    max_debit: float
    evidence: str


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float


@dataclass(frozen=True)
class WalkSettings:
    step: float
    interval: int


def load_plan(path):
    payload = json.loads(path.read_text())
    expected = {int(key): value for key, value in payload["expected_net"].items()}
    lots = [
        Lot(**{**row, "legs": {int(key): side for key, side in row["legs"].items()}})
        for row in payload["lots"]
    ]
    if not lots or len({lot.name for lot in lots}) != len(lots):
        raise ValueError("The plan needs unique recovery lots")
    for lot in lots:
        if (
            type(lot.contracts) is not int
            or lot.contracts < 1
            or not (1 <= len(lot.legs) <= 4)
            or any(
                type(side) is not int or side not in (-1, 1)
                for side in lot.legs.values()
            )
            or not math.isfinite(lot.max_debit)
            or lot.max_debit < 0
            or not lot.evidence
        ):
            raise ValueError(f"Invalid quantity, price or evidence for {lot.name}")
    ids = set().union(*(lot.legs.keys() for lot in lots))
    if set(expected) != ids or any(type(qty) is not int for qty in expected.values()):
        raise ValueError("The plan must state the observed net for every target conId")
    valid_until = datetime.fromisoformat(payload["valid_until"])
    if valid_until.tzinfo is None:
        raise ValueError("The plan needs a timezone-aware expiry")
    return lots, expected, valid_until


def reserve_existing_orders(orders, account, positions, targets):
    """Reserve outstanding reductions. Reject unknown and conflicting orders."""
    reserved = Counter()
    for trade in orders:
        order = trade.order
        if order.account and order.account != account:
            continue
        c = trade.contract
        if c.secType not in {"OPT", "BAG"}:
            continue
        if c.secType == "BAG" and not c.comboLegs:
            if any(positions[key].contract.symbol == c.symbol for key in targets):
                raise ValueError(f"Working combo on {c.symbol} has unknown legs")
            continue
        legs = (
            [(leg.conId, leg.action, leg.ratio) for leg in c.comboLegs]
            if c.secType == "BAG"
            else [(c.conId, "BUY", 1)]
        )
        overlapping = [
            (cid, action, ratio) for cid, action, ratio in legs if cid in targets
        ]
        if not overlapping:
            continue
        if order.action not in {"BUY", "SELL"}:
            raise ValueError(f"Unknown working order side on {c.symbol}")
        remaining = float(order.totalQuantity) - float(trade.orderStatus.filled)
        if not math.isfinite(remaining) or remaining < 0:
            raise ValueError(f"Unknown remaining working quantity on {c.symbol}")
        for cid, action, ratio in overlapping:
            if action not in {"BUY", "SELL"} or ratio < 1:
                raise ValueError(f"Unknown working order leg on {c.symbol}")
            buys = (action == "BUY") == (order.action == "BUY")
            if (positions[cid].position > 0) == buys:
                raise ValueError(f"Conflicting working order on {c.symbol} conId {cid}")
            reserved[cid] += remaining * ratio
    return reserved


async def portfolio(ib, account, lots, expected):
    positions = {
        p.contract.conId: p
        for p in await ib.reqPositionsAsync()
        if p.account == account
    }
    intended = Counter()
    for lot in lots:
        for cid, sign in lot.legs.items():
            p = positions.get(cid)
            if p is None or p.position != expected[cid] or p.position * sign <= 0:
                raise ValueError(
                    f"Position changed or has wrong side for {lot.name} conId {cid}"
                )
            c = p.contract
            if (
                c.secType != "OPT"
                or c.currency != "USD"
                or c.multiplier != "100"
                or c.symbol != lot.symbol
            ):
                raise ValueError(
                    f"Contract differs from recovery plan for {lot.name} conId {cid}"
                )
            expected_expiry = datetime.strptime(
                c.lastTradeDateOrContractMonth, "%Y%m%d"
            ).date()
            if expected_expiry < datetime.now(UTC).date():
                raise ValueError(f"Expired option in {lot.name}")
            intended[cid] += lot.contracts
    reserved = reserve_existing_orders(
        await ib.reqAllOpenOrdersAsync(), account, positions, intended
    )
    for cid, units in intended.items():
        if units + reserved[cid] > abs(positions[cid].position):
            raise ValueError(
                f"Recovering conId {cid} would consume units reserved by another order"
            )
    return positions


def close_order(account, lot, positions, ref, limit=None):
    # Define BAG actions in the closing direction. Buying the BAG pays a positive debit.
    options = [
        (
            Option(conId=cid, exchange="SMART", currency="USD"),
            "BUY" if sign < 0 else "SELL",
        )
        for cid, sign in lot.legs.items()
    ]
    contract = build_trade_contract(lot.symbol, options)
    action = "BUY" if len(options) > 1 else options[0][1]
    if len(options) == 1:
        con_id = options[0][0].conId
        actual = positions[con_id].contract
        contract = Option(
            actual.symbol,
            actual.lastTradeDateOrContractMonth,
            actual.strike,
            actual.right,
            "SMART",
            multiplier="100",
            currency="USD",
            conId=con_id,
            tradingClass=actual.tradingClass,
        )
        if action != "BUY":
            raise ValueError(
                "Single-leg sales require explicit minimum credit and are unsupported"
            )
    price = lot.max_debit if limit is None else limit
    if not math.isfinite(price) or price > lot.max_debit:
        raise ValueError(
            f"Limit {price} for {lot.name} must be finite and at most its"
            f" ${lot.max_debit:.2f} cap"
        )
    order = LimitOrder(
        action, lot.contracts, price, tif="DAY", account=account, orderRef=ref
    )
    return contract, order


def _two_sided(ticker):
    bid, ask = ticker.bid, ticker.ask
    usable = all(
        isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in (bid, ask)
    )
    return usable and bid <= ask


async def leg_quotes(ib, con_ids):
    """Bid and ask per leg. Refuses one-sided legs and quotes IB reports as delayed."""
    ib.reqMarketDataType(DELAYED_FALLBACK)
    contracts = [Option(conId=cid, exchange="SMART") for cid in con_ids]
    await ib.qualifyContractsAsync(*contracts)
    tickers = {c.conId: ib.reqMktData(c, "", False, False) for c in contracts}
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + QUOTE_TIMEOUT_SECONDS
        while not all(_two_sided(t) for t in tickers.values()):
            if loop.time() >= deadline:
                raise RuntimeError("No two-sided quote for every leg; not walking")
            await asyncio.sleep(POLL_SECONDS)
    finally:
        for contract in contracts:
            ib.cancelMktData(contract)
    if any(t.marketDataType != REAL_TIME for t in tickers.values()):
        raise RuntimeError("IB reports delayed leg quotes; walking needs live quotes")
    return {cid: Quote(t.bid, t.ask) for cid, t in tickers.items()}


def combo_debits(lot, quotes):
    """Closing debit per share at the legs' mid and at the natural price.

    Closing buys the short legs back (natural: their ask) and sells the long legs
    (natural: their bid).
    """
    legs = lot.legs.items()
    mid = sum(-sign * (quotes[cid].bid + quotes[cid].ask) / 2 for cid, sign in legs)
    natural = sum(
        quotes[cid].ask if sign < 0 else -quotes[cid].bid for cid, sign in legs
    )
    return mid, natural


def walk_prices(start, cap, step):
    """Debits from the rounded mid up to the cap, one step apart, in whole cents."""
    if not all(math.isfinite(value) for value in (start, cap, step)):
        raise ValueError("Walk prices must be finite")
    first, last, stride = (round(value * 100) for value in (start, cap, step))
    if stride < 1:
        raise ValueError("The walk step must be at least one cent")
    if first < 1:
        raise ValueError("The combo mid must be a positive debit")
    if first > last:
        raise ValueError(f"The combo mid ${start:.2f} is above the walk cap ${cap:.2f}")
    rungs = range(first, last + 1, stride)
    cents = [*rungs] if rungs[-1] == last else [*rungs, last]
    return [c / 100 for c in cents]


def widest_wing(lot, positions):
    """Widest strike distance per right; a defined-risk lot never costs more to close.

    Every right must hold as many long legs as short ones.
    """
    rights = {positions[cid].contract.right for cid in lot.legs}
    by_right = {
        right: [
            (sign, float(positions[cid].contract.strike))
            for cid, sign in lot.legs.items()
            if positions[cid].contract.right == right
        ]
        for right in rights
    }
    for right, legs in by_right.items():
        if sum(sign for sign, _ in legs) != 0:
            raise ValueError(
                f"Walking {lot.name} needs a long leg covering each short {right}"
            )
    return max(
        max(strike for _, strike in legs) - min(strike for _, strike in legs)
        for legs in by_right.values()
    )


async def plan_walk(ib, lot, positions, step):
    """Quote the lot and lay out its walk from the combo mid up to its cap."""
    wing = widest_wing(lot, positions)
    if lot.max_debit > wing:
        raise ValueError(
            f"Cap ${lot.max_debit:.2f} for {lot.name} is above its ${wing:.2f} wing"
        )
    mid, natural = combo_debits(lot, await leg_quotes(ib, list(lot.legs)))
    print(
        f"{lot.name}: mid ${mid:.3f}, natural ${natural:.2f},"
        f" cap ${lot.max_debit:.2f}, wing ${wing:.2f}",
        flush=True,
    )
    return walk_prices(mid, lot.max_debit, step), mid, natural


async def walk(ib, trade, prices, interval, valid_until, sleep=asyncio.sleep):
    """Raise the working order's limit in place, one price per interval, until it ends.

    The order was placed at prices[0].
    """
    for price in prices[1:]:
        await sleep(interval)
        # ib_async sends a modification before asserting that the order is still
        # live, so check right before placeOrder, with no await in between.
        if trade.isDone() or datetime.now(UTC) >= valid_until:
            return
        trade.order.lmtPrice = price  # ib_async modifies an order through its object
        ib.placeOrder(trade.contract, trade.order)
        status = trade.orderStatus
        print(
            f"{trade.order.orderRef}: limit ${price:.2f}"
            f" ({status.status}, filled {status.filled:g})",
            flush=True,
        )


async def wait_until(predicate, seconds):
    """Poll until predicate() holds; False if it still fails after `seconds`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not predicate():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(POLL_SECONDS)
    return True


async def _working_at_ib(ib, ref):
    return [
        t
        for t in await ib.reqAllOpenOrdersAsync()
        if t.order.orderRef == ref and not t.isDone()
    ]


async def confirm_not_working(ib, trade):
    """Make sure IB no longer works the order, whatever its local status says.

    ib_async marks an order Cancelled on error codes it does not know although IB
    may still be working it. IB's open-order list is authoritative.
    """
    ref = trade.order.orderRef
    working = await _working_at_ib(ib, ref)
    if not working:
        return
    for stale in working:
        ib.cancelOrder(stale.order)
    await wait_until(lambda: all(t.isDone() for t in working), CANCEL_WAIT_SECONDS)
    if await _working_at_ib(ib, ref):
        raise RuntimeError(
            f"{ref} is still working at IB; cancel it in TWS and reconcile"
        )


async def settle(ib, trade, requested):
    """Wait for the order to end, cancelling an unfilled remainder; return its fill."""
    if not await wait_until(trade.isDone, FILL_WAIT_SECONDS):
        ib.cancelOrder(trade.order)
        await wait_until(trade.isDone, CANCEL_WAIT_SECONDS)
    await confirm_not_working(ib, trade)
    await wait_until(
        lambda: trade.filled() == trade.orderStatus.filled, EXECUTION_WAIT_SECONDS
    )
    confirmed = trade.filled()
    if not trade.isDone() or confirmed != trade.orderStatus.filled:
        raise RuntimeError(
            f"Unconfirmed execution for {trade.order.orderRef}; inspect the journal before retrying"
        )
    print(
        f"{trade.order.orderRef}: {trade.orderStatus.status}, filled {confirmed:g}/{requested}",
        flush=True,
    )
    return confirmed


def append_journal(journal, record):
    """Append one record and force it to disk before anything else happens."""
    journal.write(json.dumps(record) + "\n")
    journal.flush()
    os.fsync(journal.fileno())


async def close_lot(ib, account, lot, positions, journal, valid_until, walking):
    """Journal the intent, submit the close (walking it if asked), journal the result."""
    ref = f"TastyAgent_Recovery_{uuid4().hex}"
    intent = {
        "intent": ref,
        "lot": lot.name,
        "contracts": lot.contracts,
        "conIds": list(lot.legs),
        "max_debit": lot.max_debit,
    }
    prices = None
    if walking:
        prices, mid, natural = await plan_walk(ib, lot, positions, walking.step)
        intent = {
            **intent,
            "walk": {
                "mid": round(mid, 4),
                "natural": round(natural, 4),
                "start": prices[0],
                "step": walking.step,
                "interval": walking.interval,
            },
        }
    contract, order = close_order(
        account, lot, positions, ref, limit=prices[0] if prices else None
    )
    append_journal(journal, intent)
    trade = ib.placeOrder(contract, order)
    try:
        if prices:
            await walk(ib, trade, prices, walking.interval, valid_until)
    except BaseException:
        # Interrupted mid-walk: do not leave the order working unattended.
        if not trade.isDone():
            ib.cancelOrder(trade.order)
        raise
    filled = await settle(ib, trade, lot.contracts)
    append_journal(
        journal,
        {
            "result": ref,
            "status": trade.orderStatus.status,
            "filled": filled,
            "avg_fill": trade.orderStatus.avgFillPrice if filled else None,
            "last_limit": trade.order.lmtPrice,
        },
    )
    return filled


async def run(args):
    lots, expected, valid_until = load_plan(args.plan)
    if datetime.now(UTC) >= valid_until:
        raise ValueError("Recovery plan expired")
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=True)
    settings = load_settings()
    if settings.mode is not TradingMode.SANDBOX or (
        settings.ibkr_sandbox_host,
        settings.ibkr_sandbox_port,
    ) == (settings.ibkr_live_host, settings.ibkr_live_port):
        raise ValueError("Recovery requires a separate paper gateway and sandbox mode")
    walking = (
        WalkSettings(settings.ibkr_walk_step, settings.ibkr_walk_interval)
        if args.walk
        else None
    )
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
        positions = await portfolio(ib, account, lots, expected)
        for lot in lots:
            label = " / ".join(
                f"{positions[cid].contract.localSymbol.strip()} {'buy' if sign < 0 else 'sell'}"
                for cid, sign in lot.legs.items()
            )
            print(
                f"{lot.name} {lot.contracts} × {label} | debit limit ${lot.max_debit:.2f}/share | {lot.evidence}"
            )
            if walking:
                prices, _, _ = await plan_walk(ib, lot, positions, walking.step)
                print(
                    f"  walk: {len(prices)} prices, ${prices[0]:.2f} to"
                    f" ${prices[-1]:.2f}, one every {walking.interval} s",
                    flush=True,
                )
        if not args.execute:
            print("Read-only preview. No orders submitted.")
            return
        incomplete = []
        with args.journal.open("x") as journal:
            pending = list(lots)
            for lot in lots:
                if datetime.now(UTC) >= valid_until:
                    raise RuntimeError("Recovery plan expired during execution")
                positions = await portfolio(ib, account, pending, expected)
                filled = await close_lot(
                    ib, account, lot, positions, journal, valid_until, walking
                )
                for cid, sign in lot.legs.items():
                    expected[cid] -= sign * filled
                pending.pop(0)
                if filled != lot.contracts:
                    incomplete.append(
                        f"{lot.name}: {lot.contracts - filled:g} remaining"
                    )
        actual = {
            p.contract.conId: p.position
            for p in await ib.reqPositionsAsync()
            if p.account == account
        }
        if any(actual.get(cid, 0) != qty for cid, qty in expected.items()):
            raise RuntimeError(
                "Post-close net positions differ from the plan; reconcile before submitting anything else"
            )
        print("Confirmed fills and checked resulting account quantities.")
        if incomplete:
            raise SystemExit(
                "Unfilled at the reviewed limits: " + "; ".join(incomplete)
            )
    finally:
        ib.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path, help="Verified recovery plan JSON")
    parser.add_argument(
        "--execute", action="store_true", help="Submit the reviewed paper limit orders"
    )
    parser.add_argument(
        "--journal", type=Path, help="New file for order intents and results"
    )
    parser.add_argument(
        "--walk",
        action="store_true",
        help="Start spreads at the live combo mid and raise the limit in place up to max_debit",
    )
    parser.add_argument("--client-id", type=int, default=8937)
    args = parser.parse_args()
    if args.execute and args.journal is None:
        parser.error("--execute requires --journal")
    asyncio.run(run(args))
