"""Prepare defensive orders without side effects, then submit after broker interlocks."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
import math
from time import monotonic
from typing import Any, Callable
from uuid import uuid4

from ib_async import Contract, Order
from ib_async import Trade as BrokerTrade

from ..db.models import Trade
from ..ibkr.client import order_lookup_lock
from ..ibkr.order_sides import leg_sides
from ..ibkr.orders import build_opening_credit_order, build_trade_contract
from ..ibkr.placer import (
    CANCEL_CONFIRM_TIMEOUT_SECONDS,
    EXECUTION_POLL_SECONDS,
    EXECUTION_WAIT_SECONDS,
    ORDER_LOOKUP_TIMEOUT_SECONDS,
    IBKRPlacer,
)
from ..models import Action, CandidateTrade
from ..risk.session import account_modes
from ..scheduler import is_market_open
from .reconciliation import (
    CANCELLED,
    bind_order,
    broker_account,
    outstanding_tp_ref,
    prepare_order,
    reconcile_broker_activity,
    release_take_profit,
)


class RollBlocked(RuntimeError):
    """No position-changing order was submitted by this invocation."""


class UnsupportedRoll(RollBlocked):
    """The requested adjustment cannot be represented by a supported native combo."""


@dataclass(frozen=True)
class PreparedOrder:
    contract: Contract
    order: Order
    credit_per_share: float


def _money(value: float) -> Decimal:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise RollBlocked("Expected a finite nonnegative option price")
    return amount


async def _difference(placer, trade, candidate):
    """One BAG unit transforms one strategy contract. Persisted leg sizes are totals."""
    if trade.contracts <= 0 or not trade.legs:
        raise RollBlocked("The original position has no tradable quantity")
    quantities = Counter()
    options = {}
    qualified = {}
    for legs, original in (
        (trade.legs, True),
        (candidate.legs if candidate else (), False),
    ):
        for leg in legs:
            key = (str(leg.expiration), leg.option_type.lower(), leg.strike)
            if key not in qualified:
                opt = await placer._qualify_leg(trade.symbol, leg)
                if not opt or not opt.conId:
                    raise RollBlocked(f"Could not qualify {trade.symbol} {key}")
                qualified[key] = opt
            opt = qualified[key]
            size = leg.quantity
            if not isinstance(size, int) or size <= 0:
                raise RollBlocked("Invalid option leg quantity")
            if original:
                size, remainder = divmod(size, trade.contracts)
                if remainder:
                    raise RollBlocked(
                        "Original leg quantity is not a whole strategy ratio"
                    )
            if leg.action not in (Action.BUY_TO_OPEN, Action.SELL_TO_OPEN):
                raise RollBlocked(f"Unexpected position leg action {leg.action}")
            sign = 1 if leg.action == Action.BUY_TO_OPEN else -1
            quantities[opt.conId] += (-1 if original else 1) * sign * size
            options[opt.conId] = opt

    changes = [(options[key], n) for key, n in quantities.items() if n]
    if not changes:
        raise RollBlocked("The position and target are identical")
    if len(changes) > 4:
        raise UnsupportedRoll(f"SMART adjustment requires {len(changes)} option legs")
    if len(changes) == 1 and abs(changes[0][1]) != 1:
        raise UnsupportedRoll("Single-leg adjustment has a non-unit strategy ratio")

    contract = build_trade_contract(
        trade.symbol, [(opt, "BUY" if n > 0 else "SELL") for opt, n in changes]
    )
    if len(changes) > 1:
        for item, (_, n) in zip(contract.comboLegs, changes, strict=True):
            item.ratio = abs(n)
    return contract, changes[0][1]


def _priced_order(placer, trade, contract, single_change, cash, order_ref):
    # Positive cash is credit. The BAG leg actions describe the result of BUY 1 BAG.
    account = broker_account(placer.client)
    if not order_ref or not account:
        raise RollBlocked("A broker account and persisted order reference are required")
    combo = contract.secType == "BAG"
    single_action = "BUY" if single_change > 0 else "SELL"
    if not combo and (
        (single_change > 0 and cash > 0) or (single_change < 0 and cash < 0)
    ):
        raise RollBlocked("Option order direction is inconsistent with its price")
    order = build_opening_credit_order(
        trade.contracts,
        float(abs(cash)),
        account=account,
        order_ref=order_ref,
        is_combo=combo,
        single_leg_action=single_action,
    )
    if combo:
        order.lmtPrice = -float(cash)
    order.orderId = placer.ib.client.getReqId()
    return PreparedOrder(contract, order, float(cash))


def roll_credit_bounds(
    candidate: CandidateTrade,
    exit_debit_total: float,
    contracts: int,
    *,
    min_credit_per_share: float = 0.0,
) -> tuple[Decimal, Decimal]:
    """Return ``(start_credit, floor_credit)`` per share, rounded up to whole cents."""
    if contracts <= 0:
        raise RollBlocked("The original position has no tradable quantity")
    mid = (
        _money(candidate.net_credit) - _money(exit_debit_total) / contracts
    ) / 100
    if mid <= 0:
        raise RollBlocked("The adjustment has no positive net credit")
    floor = max(mid * Decimal("0.90"), _money(min_credit_per_share)).quantize(
        Decimal("0.01"), rounding=ROUND_CEILING
    )
    start = max(mid.quantize(Decimal("0.01"), rounding=ROUND_CEILING), floor)
    return start, floor


def roll_walk_credits(
    candidate: CandidateTrade,
    exit_debit_total: float,
    contracts: int,
    walk_step: float = 0.01,
    *,
    min_credit_per_share: float = 0.0,
) -> list[Decimal]:
    """Descending per-share credit rungs from combo mid down to the 90%-mid floor."""
    if not math.isfinite(walk_step) or walk_step < 0.01:
        raise RollBlocked("Roll walk step must be at least one penny")
    start, floor = roll_credit_bounds(
        candidate,
        exit_debit_total,
        contracts,
        min_credit_per_share=min_credit_per_share,
    )
    step = _money(walk_step).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    credits: list[Decimal] = []
    current = start
    while current > floor:
        credits.append(current)
        current = max(floor, (current - step).quantize(Decimal("0.01")))
    credits.append(floor)
    return credits


async def prepare_roll_order(
    placer: IBKRPlacer,
    trade: Trade,
    candidate: CandidateTrade,
    exit_debit_total: float,
    *,
    order_ref: str,
    min_credit_per_share: float = 0.0,
    credit_per_share: float | Decimal | None = None,
) -> PreparedOrder:
    if candidate.symbol != trade.symbol or trade.contracts <= 0:
        raise RollBlocked(
            "Original and target must have the same symbol and positive size"
        )
    _, floor = roll_credit_bounds(
        candidate,
        exit_debit_total,
        trade.contracts,
        min_credit_per_share=min_credit_per_share,
    )
    if credit_per_share is None:
        limit = floor
    else:
        limit = _money(credit_per_share).quantize(
            Decimal("0.01"), rounding=ROUND_CEILING
        )
        if limit < floor:
            raise RollBlocked("Roll credit is below the defended floor")
    contract, change = await _difference(placer, trade, candidate)
    return _priced_order(placer, trade, contract, change, limit, order_ref)


async def prepare_close_order(
    placer: IBKRPlacer,
    trade: Trade,
    cost_to_close: float,
    *,
    order_ref: str,
) -> PreparedOrder:
    contract, change = await _difference(placer, trade, None)
    debit = (_money(cost_to_close) / (100 * trade.contracts)).quantize(Decimal("0.01"))
    return _priced_order(placer, trade, contract, change, -debit, order_ref)


def _directions(contract, order):
    """IBKR interprets every BAG leg relative to the parent order's direction."""
    try:
        return leg_sides(contract, order.action)
    except ValueError as err:
        raise RollBlocked("Broker returned an unknown order direction") from err


def _check_foreign_orders(working, prepared, own_tps, is_sibling_tp=None):
    """Raise for an order in the way of the prepared one.

    Return the take-profits of other lots that are in its way and that the caller
    may suspend, when ``is_sibling_tp`` tells them apart.
    """
    wish = _directions(prepared.contract, prepared.order)
    siblings = []
    for broker_trade in working:
        if broker_trade in own_tps:
            continue
        order = broker_trade.order
        if (
            order.account
            and prepared.order.account
            and order.account != prepared.order.account
        ):
            continue
        if order.orderRef == prepared.order.orderRef:
            raise RollBlocked(f"Order already submitted under {order.orderRef}")
        contract = broker_trade.contract
        if contract.secType not in ("BAG", "OPT", "FOP"):
            continue
        if contract.secType == "BAG" and not contract.comboLegs:
            if contract.symbol == prepared.contract.symbol:
                raise RollBlocked("Cannot establish legs of an outstanding combination")
            continue
        existing = _directions(contract, order)
        if any(wish[key] != existing[key] for key in wish.keys() & existing.keys()):
            if is_sibling_tp is not None and is_sibling_tp(broker_trade):
                siblings.append(broker_trade)
                continue
            raise RollBlocked(
                f"Conflicting working order {order.orderId} on an adjustment leg"
            )
    return siblings


def _is_own_tp(broker_trade, trade, account, client_id, tp_order_ref):
    order = broker_trade.order
    if order.account != account:
        return False
    ref = order.orderRef or ""
    legacy = f"TastyAgent_TP_{trade.id}"
    if tp_order_ref:
        if ref != tp_order_ref:
            return False
    elif (
        ref != legacy
        and not ref.startswith(legacy + "_")
        and not (trade.tp_order_id and ref.startswith("TastyAgent_tp_"))
    ):
        return False
    if getattr(order, "clientId", None) != client_id:
        return False
    return not trade.tp_order_id or str(order.orderId) == str(trade.tp_order_id)


def _filled(tp):
    return bool(tp.fills or tp.orderStatus.filled or tp.orderStatus.status == "Filled")


# Statuses with which IB confirms that it has cancelled an order.
ENDED = frozenset({"Cancelled", "ApiCancelled"})
# IB reports an order it rejected as Inactive; ib_async alone marks it Cancelled.
DEAD = ENDED | {"Inactive"}


def _undecided(history, on_record):
    """This lot's take-profits from the socket cache that can still matter.

    With a take-profit on record, the cache holds that one order and its recorded
    cancellation must be confirmed. With none on record, the cache holds the lot's
    earlier attempts: IB leaves one dead order there for every take-profit it
    rejected. Ended without a fill and absent from IB's working orders, such an
    order can no longer change the position and is no reason to stop a close.
    """
    if on_record:
        return history
    return [tp for tp in history if _filled(tp) or tp.orderStatus.status not in DEAD]


def _is_sibling_tp(broker_trade, account, client_id):
    """Another lot's take-profit that this client placed and may therefore cancel."""
    order = broker_trade.order
    return (
        order.account == account
        and getattr(order, "clientId", None) == client_id
        and (order.orderRef or "").lower().startswith("tastyagent_tp_")
    )


async def _suspend(ib, take_profits, timeout, on_cancelled=None):
    """Cancel other lots' take-profits and wait until IB confirms every cancel.

    IB allows one side per option contract, so they cannot rest while the prepared
    order works. Every take-profit IB confirms as cancelled is reported through
    ``on_cancelled``, also when another one fails, so that the audit can attach a
    new one as soon as nothing opposes it.
    """
    blocked = RollBlocked(
        "Take-profit of another lot is in the way and its cancellation is"
        " unconfirmed or it filled"
    )
    if any(_filled(tp) for tp in take_profits):
        raise blocked
    for tp in take_profits:
        if tp.orderStatus.status not in ENDED | {"PendingCancel"}:
            ib.cancelOrder(tp.order)
    deadline = monotonic() + timeout
    try:
        while any(tp.orderStatus.status not in ENDED for tp in take_profits):
            if any(_filled(tp) for tp in take_profits) or monotonic() >= deadline:
                raise blocked
            await asyncio.sleep(min(0.05, timeout))
        if any(_filled(tp) for tp in take_profits):
            raise blocked
    finally:
        if on_cancelled is not None:
            for tp in take_profits:
                if tp.orderStatus.status in ENDED:
                    on_cancelled(tp)


async def cancel_take_profit(
    placer: IBKRPlacer,
    trade: Trade,
    account: str,
    *,
    tp_order_ref: str | None = None,
    timeout: float = CANCEL_CONFIRM_TIMEOUT_SECONDS,
) -> BrokerTrade | None:
    """Cancel the lot's working take-profit and return it once IB has ended it.

    Returns None when IB works no take-profit for the lot. A take-profit that fills
    before the cancel arrives is returned as well: its status tells the two apart.
    """
    ib = placer.ib
    try:
        async with order_lookup_lock():
            working = await asyncio.wait_for(
                ib.reqAllOpenOrdersAsync(), ORDER_LOOKUP_TIMEOUT_SECONDS
            )
    except (TimeoutError, ConnectionError, OSError) as err:
        raise RollBlocked("Could not verify outstanding broker orders") from err
    own = [
        t
        for t in working
        if _is_own_tp(t, trade, account, ib.client.clientId, tp_order_ref)
    ]
    if not own:
        return None
    if len(own) > 1:
        raise RollBlocked("Multiple take-profit orders require reconciliation")
    tp = own[0]
    over = ENDED | {"Filled"}
    if tp.orderStatus.status not in over | {"PendingCancel"}:
        ib.cancelOrder(tp.order)
    deadline = monotonic() + timeout
    while tp.orderStatus.status not in over:
        if monotonic() >= deadline:
            raise RollBlocked(
                f"Cancellation of take-profit {tp.order.orderId} is unconfirmed"
            )
        await asyncio.sleep(min(0.05, timeout))
    return tp


async def submit_prepared_order(
    placer: IBKRPlacer,
    trade: Trade,
    prepared: PreparedOrder,
    *,
    tp_cancelled_id: str | None = None,
    tp_order_ref: str | None = None,
    timeout: float = 8.0,
    on_tp_cancelled: Callable[[BrokerTrade], None] | None = None,
    on_sibling_tp_cancelled: Callable[[BrokerTrade], None] | None = None,
    may_suspend: Callable[[BrokerTrade], bool] | None = None,
) -> BrokerTrade:
    """Cancel only our own TP. Cancellation, timeout and partial fills cannot imply a close.

    A take-profit of another lot that rests on the other side of one of the order's
    contracts is suspended first, if ``may_suspend`` allows it: IB allows one side
    per option contract. Nothing is cancelled before every check that needs no
    cancellation has passed, and this lot's own take-profit is cancelled last.

    The caller persists the intent and reserved broker ID before invoking this method.
    A broker placement exception can mean delivery was uncertain; reconcile by reference.
    """
    ib = placer.ib
    account = prepared.order.account
    client_id = ib.client.clientId

    async def working_orders():
        try:
            async with order_lookup_lock():
                return await asyncio.wait_for(ib.reqAllOpenOrdersAsync(), timeout)
        except (TimeoutError, ConnectionError, OSError) as err:
            raise RollBlocked("Could not verify outstanding broker orders") from err

    def suspendable(broker_trade):
        return _is_sibling_tp(broker_trade, account, client_id) and (
            may_suspend is None or may_suspend(broker_trade)
        )

    working = await working_orders()
    cached = list(ib.trades())
    if any(t.order.orderRef == prepared.order.orderRef for t in cached):
        raise RollBlocked(f"Broker already knows order {prepared.order.orderRef}")
    own_tps = [
        t for t in working if _is_own_tp(t, trade, account, client_id, tp_order_ref)
    ]
    siblings = _check_foreign_orders(working, prepared, own_tps, suspendable)
    known = own_tps or _undecided(
        [t for t in cached if _is_own_tp(t, trade, account, client_id, tp_order_ref)],
        on_record=bool(trade.tp_order_id or tp_order_ref),
    )
    if len(known) > 1:
        raise RollBlocked("Multiple take-profit orders require reconciliation")
    tp = known[0] if known else None
    if tp is not None:
        if _filled(tp):
            raise RollBlocked(
                "Take-profit has executions; reconcile remaining position"
            )
        if tp.orderStatus.status not in ENDED and not own_tps:
            raise RollBlocked("Take-profit cancellation is not confirmed")
    elif (trade.tp_order_id or tp_order_ref) and (
        not trade.tp_order_id or str(tp_cancelled_id) != str(trade.tp_order_id)
    ):
        raise RollBlocked(
            f"No broker acknowledgement for take-profit {trade.tp_order_id}"
        )

    if siblings:
        await _suspend(ib, siblings, timeout, on_sibling_tp_cancelled)
    if tp is not None:
        if tp.orderStatus.status not in ENDED:
            if tp.orderStatus.status != "PendingCancel":
                ib.cancelOrder(tp.order)
            deadline = monotonic() + timeout
            while tp.orderStatus.status not in ENDED:
                if _filled(tp) or monotonic() >= deadline:
                    raise RollBlocked(
                        "Take-profit cancellation unconfirmed or partially filled"
                    )
                await asyncio.sleep(min(0.05, timeout))
        if _filled(tp):
            raise RollBlocked("Take-profit filled during cancellation")

    if own_tps or siblings:
        working = await working_orders()
        if any(_is_own_tp(t, trade, account, client_id, tp_order_ref) for t in working):
            raise RollBlocked("Broker still reports the take-profit as working")
        if own_tps and _filled(own_tps[0]):
            raise RollBlocked("Take-profit filled during cancellation")
        _check_foreign_orders(working, prepared, [])
    if tp is not None and on_tp_cancelled is not None:
        on_tp_cancelled(tp)
    return ib.placeOrder(prepared.contract, prepared.order)


async def walk_roll_order(
    ledger: Any,
    placer: IBKRPlacer,
    trade: Trade,
    candidate: CandidateTrade,
    exit_debit_total: float,
    *,
    reason: str,
    account: str,
    mode: Any = None,
    min_credit_per_share: float = 0.0,
    cancel_timeout: float | None = None,
    may_suspend: Callable[[BrokerTrade], bool] | None = None,
) -> str:
    """Walk an atomic credit roll from combo mid down to its 90%-mid floor.

    Each step submits a fresh DAY combo order and, if unfilled after
    ``placer.walk_interval`` seconds, cancels it and waits up to
    ``CANCEL_CONFIRM_TIMEOUT_SECONDS`` for IB confirmation before either stepping
    down 1 tick or releasing ``management_slot`` cleanly at the floor.
    """
    if candidate.symbol != trade.symbol or trade.contracts <= 0:
        raise RollBlocked(
            "Original and target must have the same symbol and positive size"
        )
    walk_step = float(getattr(placer, "walk_step", 0.01))
    walk_interval = float(getattr(placer, "walk_interval", 5))
    execution_wait = float(
        getattr(placer, "execution_wait", EXECUTION_WAIT_SECONDS)
    )
    confirm_limit = (
        CANCEL_CONFIRM_TIMEOUT_SECONDS
        if cancel_timeout is None
        else float(cancel_timeout)
    )

    credits = roll_walk_credits(
        candidate,
        exit_debit_total,
        trade.contracts,
        walk_step,
        min_credit_per_share=min_credit_per_share,
    )
    contract, change = await _difference(placer, trade, candidate)
    ib = placer.ib
    last_cancelled_tp_id: str | None = None

    async def _await_verified_roll(
        intent: Any, broker_trade: Any, min_units: int
    ) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + execution_wait
        while True:
            ledger.s.refresh(trade)
            reconcile_broker_activity(
                ledger, [broker_trade], ib.fills(), account=account, mode=mode
            )
            ledger.s.refresh(intent)
            ledger.s.refresh(trade)
            if intent.terminal and intent.applied >= min_units:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(EXECUTION_POLL_SECONDS)

    for idx, credit in enumerate(credits):
        if idx > 0 and not is_market_open():
            raise RollBlocked("Market closed during the roll walk")

        ref = f"TastyAgent_ROLL_{trade.id}_{uuid4().hex}"
        prepared = _priced_order(placer, trade, contract, change, credit, ref)
        intent = prepare_order(
            ledger,
            trade,
            "roll",
            account=account,
            replacement=candidate,
            reason=reason,
            order_ref=ref,
        )
        try:
            intent.spec = {**intent.spec, "bag_action": prepared.order.action}
            prepared.order.account = account
            bind_order(
                ledger,
                intent,
                order_id=prepared.order.orderId,
                status="Submitting",
            )
            tp_ref = outstanding_tp_ref(ledger, trade.id, account)
        except Exception:
            ledger.s.rollback()
            bind_order(ledger, intent, status="Aborted")
            raise

        def confirm_tp_cancel(cancelled: BrokerTrade) -> None:
            nonlocal last_cancelled_tp_id
            last_cancelled_tp_id = str(cancelled.order.orderId)
            reconcile_broker_activity(
                ledger, [cancelled], ib.fills(), account=account, mode=mode
            )
            if str(trade.tp_order_id) == str(cancelled.order.orderId):
                trade.tp_order_id = None
                ledger.s.commit()

        def release_sibling_tp(cancelled: BrokerTrade) -> None:
            # Retire the other lot's take-profit now, so the audit can attach a
            # new one as soon as nothing opposes it.
            release_take_profit(
                ledger,
                cancelled,
                ib.fills(),
                account=account,
                modes=account_modes(mode) if mode is not None else None,
                mode=mode,
            )

        try:
            bt = await submit_prepared_order(
                placer,
                trade,
                prepared,
                tp_cancelled_id=last_cancelled_tp_id,
                tp_order_ref=tp_ref,
                on_tp_cancelled=confirm_tp_cancel,
                on_sibling_tp_cancelled=release_sibling_tp,
                may_suspend=may_suspend,
            )
        except RollBlocked as err:
            bind_order(ledger, intent, status="Aborted")
            ledger.record_event(trade, "blocked", str(err))
            raise
        except BaseException:
            bind_order(ledger, intent, status="Unknown")
            raise

        bind_order(
            ledger,
            intent,
            order_id=bt.order.orderId,
            perm_id=bt.order.permId,
            status=bt.orderStatus.status,
        )
        reconcile_broker_activity(
            ledger, [bt], ib.fills(), account=account, mode=mode
        )
        ledger.s.refresh(intent)
        ledger.s.refresh(trade)
        if intent.terminal:
            if intent.applied > 0:
                return ref
            raise RollBlocked(
                f"Roll ended with no confirmed fills ({bt.orderStatus.status})"
            )

        init_status = getattr(bt.orderStatus, "status", "")
        init_filled = float(getattr(bt.orderStatus, "filled", 0) or 0)
        if init_status == "Filled" or init_filled >= intent.requested:
            if not await _await_verified_roll(intent, bt, intent.requested):
                raise RollBlocked("Roll awaiting verified broker executions")
            return ref
        if init_status in CANCELLED:
            if init_filled > 0:
                await _await_verified_roll(intent, bt, max(1, int(init_filled)))
            if intent.terminal and intent.applied > 0:
                return ref
            raise RollBlocked("Roll cancellation awaiting verified broker quantity")

        try:
            loop = asyncio.get_running_loop()
            if walk_interval <= 0:
                await asyncio.sleep(0)
            else:
                step_deadline = loop.time() + walk_interval
                while loop.time() < step_deadline:
                    cur_st = getattr(bt.orderStatus, "status", "")
                    cur_fl = float(getattr(bt.orderStatus, "filled", 0) or 0)
                    if (
                        cur_st == "Filled"
                        or cur_st in CANCELLED
                        or cur_fl >= intent.requested
                    ):
                        break
                    await asyncio.sleep(
                        min(0.2, max(0.01, step_deadline - loop.time()))
                    )

            status = getattr(bt.orderStatus, "status", "")
            filled_qty = float(getattr(bt.orderStatus, "filled", 0) or 0)
            if status == "Filled" or filled_qty >= intent.requested:
                if not await _await_verified_roll(intent, bt, intent.requested):
                    raise RollBlocked("Roll awaiting verified broker executions")
                return ref

            if status in CANCELLED:
                if filled_qty > 0:
                    await _await_verified_roll(intent, bt, max(1, int(filled_qty)))
                else:
                    ledger.s.refresh(trade)
                    reconcile_broker_activity(
                        ledger, [bt], ib.fills(), account=account, mode=mode
                    )
                    ledger.s.refresh(intent)
                    ledger.s.refresh(trade)
                if intent.applied > 0:
                    if not intent.terminal:
                        raise RollBlocked(
                            "Roll partial fill awaiting verified broker executions"
                        )
                    return ref
                if not intent.terminal:
                    raise RollBlocked(
                        "Roll cancellation awaiting verified broker quantity"
                    )
                raise RollBlocked(f"Roll ended with no confirmed fills ({status})")

            ib.cancelOrder(bt.order)
            cancel_deadline = loop.time() + confirm_limit
            while True:
                status = getattr(bt.orderStatus, "status", "")
                if status in CANCELLED or status == "Filled":
                    break
                if loop.time() >= cancel_deadline:
                    raise RollBlocked(
                        "Roll cancellation unconfirmed; awaiting broker reconciliation"
                    )
                await asyncio.sleep(
                    min(0.1, max(0.01, cancel_deadline - loop.time()))
                )

            filled_qty = float(getattr(bt.orderStatus, "filled", 0) or 0)
            if status == "Filled" or filled_qty > intent.applied:
                await _await_verified_roll(intent, bt, max(1, int(filled_qty)))
            else:
                ledger.s.refresh(trade)
                reconcile_broker_activity(
                    ledger, [bt], ib.fills(), account=account, mode=mode
                )
                ledger.s.refresh(intent)
                ledger.s.refresh(trade)

            if intent.applied > 0:
                if not intent.terminal:
                    raise RollBlocked(
                        "Roll fill racing cancel awaiting verified broker executions"
                    )
                return ref
            if not intent.terminal:
                raise RollBlocked(
                    "Roll cancellation awaiting verified broker quantity"
                )
        except asyncio.CancelledError:
            cur_st = getattr(getattr(bt, "orderStatus", None), "status", "")
            if cur_st not in CANCELLED and cur_st != "Filled":
                try:
                    ib.cancelOrder(bt.order)
                except Exception:  # noqa: BLE001
                    pass
            raise

    raise RollBlocked(f"No roll fill at minimum credit ${credits[-1]:.2f}")

