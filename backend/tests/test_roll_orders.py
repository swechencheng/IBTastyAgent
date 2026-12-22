from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from ib_async import (
    IB,
    ComboLeg,
    CommissionReport,
    Contract,
    Execution,
    Fill,
    LimitOrder,
    Option,
    OrderStatus,
    Trade,
)
from sqlalchemy import select

from tastyagent.config import TradingMode
from tastyagent.db.models import ExecutionOrder, TradeStatus
from tastyagent.db.session import in_memory_session
from tastyagent.execution import roll_orders
from tastyagent.execution.reconciliation import pending_order
from tastyagent.execution.roll_orders import (
    RollBlocked,
    UnsupportedRoll,
    cancel_take_profit,
    prepare_close_order,
    prepare_roll_order,
    roll_walk_credits,
    submit_prepared_order,
    walk_roll_order,
)
from tastyagent.models import Action, Leg, OptionType, Strategy
from tastyagent.portfolio.ledger import Ledger

from .conftest import make_candidate


def position(symbol, strikes, units=1, trade_id=6, expiry=date(2026, 12, 18)):
    legs = [
        Leg(kind, strike, expiry, action, units)
        for (kind, action), strike in zip(
            [
                (OptionType.PUT, Action.SELL_TO_OPEN),
                (OptionType.PUT, Action.BUY_TO_OPEN),
                (OptionType.CALL, Action.SELL_TO_OPEN),
                (OptionType.CALL, Action.BUY_TO_OPEN),
            ],
            strikes,
            strict=True,
        )
    ]
    return SimpleNamespace(
        id=trade_id, symbol=symbol, legs=legs, contracts=units, tp_order_id=None
    )


def fake_placer():
    options = {}

    async def qualify(symbol, leg):
        key = (symbol, leg.expiration, leg.option_type, leg.strike)
        if key not in options:
            options[key] = Option(
                symbol,
                leg.expiration.strftime("%Y%m%d"),
                leg.strike,
                leg.option_type[0].upper(),
                "SMART",
                conId=len(options) + 1,
            )
        return options[key]

    ib = Mock()
    ib.client.clientId = 55
    ib.client.getReqId.return_value = 1234
    ib.reqAllOpenOrdersAsync = AsyncMock(return_value=[])
    ib.trades.return_value = []
    p = SimpleNamespace(
        ib=ib, client=SimpleNamespace(account="paper"), _qualify_leg=qualify
    )
    return p, options


@pytest.mark.parametrize(
    "symbol,trade_id,units,old,new,changes",
    [
        (
            "AVGO",
            6,
            1,
            [320, 310, 380, 390],
            [330, 320, 380, 390],
            {310: -1, 320: 2, 330: -1},
        ),
        (
            "NVDA",
            467,
            2,
            [130, 125, 155, 160],
            [140, 135, 155, 160],
            {125: -1, 130: 1, 135: 1, 140: -1},
        ),
    ],
)
async def test_defense_adjusts_only_changed_legs(
    symbol, trade_id, units, old, new, changes
):
    placer, opts = fake_placer()
    original = position(symbol, old, units, trade_id)
    target = position(symbol, new)
    target.net_credit = 350
    prepared = await prepare_roll_order(
        placer, original, target, 275 * units, order_ref="unique"
    )
    strikes = {c.conId: c.strike for c in opts.values()}
    assert {
        strikes[x.conId]: x.ratio * (1 if x.action == "BUY" else -1)
        for x in prepared.contract.comboLegs
    } == changes
    assert prepared.order.action == "BUY"
    assert prepared.order.totalQuantity == units
    assert prepared.order.orderId == 1234
    assert prepared.order.lmtPrice == -0.68  # ceil(0.90 * .75)
    placer.ib.placeOrder.assert_not_called()
    result = await submit_prepared_order(placer, original, prepared)
    assert result is placer.ib.placeOrder.return_value
    placer.ib.placeOrder.assert_called_once_with(prepared.contract, prepared.order)


def native_tp(placer, old, ref="TastyAgent_TP_6", status="Submitted", filled=0):
    order = LimitOrder(
        "SELL", old.contracts, -1, orderId=9, clientId=55, orderRef=ref, account="paper"
    )
    t = Trade(
        Contract(secType="BAG", symbol=old.symbol),
        order,
        OrderStatus(status=status, filled=filled),
    )
    return t


async def close_fixture():
    placer, _ = fake_placer()
    old = position("AVGO", [320, 310, 380, 390])
    old.tp_order_id = "9"
    p = await prepare_close_order(placer, old, 310, order_ref="new-close")
    return placer, old, p


async def test_cancel_acknowledged_then_recheck_then_place():
    placer, old, p = await close_fixture()
    tp = native_tp(placer, old)
    placer.ib.reqAllOpenOrdersAsync.side_effect = [[tp], []]
    placer.ib.cancelOrder.side_effect = lambda _: setattr(
        tp.orderStatus, "status", "Cancelled"
    )
    await submit_prepared_order(placer, old, p)
    placer.ib.cancelOrder.assert_called_once_with(tp.order)
    assert placer.ib.reqAllOpenOrdersAsync.await_count == 2
    assert (p.order.action, p.order.lmtPrice) == ("BUY", 3.1)


@pytest.mark.parametrize(
    "status,shares,unknown",
    [
        ("Submitted", 0, False),
        ("Filled", 1, False),
        ("Cancelled", 0.5, False),
        ("Cancelled", 0, True),
    ],
)
async def test_block_missing_partial_and_unconfirmed_tp(status, shares, unknown):
    placer, old, p = await close_fixture()
    tp = native_tp(placer, old, status=status, filled=shares)
    placer.ib.reqAllOpenOrdersAsync.return_value = [] if unknown else [tp]
    with pytest.raises(RollBlocked):
        await submit_prepared_order(placer, old, p, timeout=0.005)
    placer.ib.placeOrder.assert_not_called()


async def test_fill_while_cancel_pending_blocks_next_order():
    placer, old, p = await close_fixture()
    tp = native_tp(placer, old)
    placer.ib.reqAllOpenOrdersAsync.return_value = [tp]

    def crossed(_):
        tp.orderStatus.status = "Cancelled"
        tp.orderStatus.filled = 1

    placer.ib.cancelOrder.side_effect = crossed
    with pytest.raises(RollBlocked, match="filled"):
        await submit_prepared_order(placer, old, p)
    placer.ib.placeOrder.assert_not_called()


async def test_tp_fill_racing_a_refused_cancel_never_sends_the_close():
    """IB answers a cancel that crossed the fill with 10148 "state: Filled" before the
    Filled status. Read as Cancelled, the TP looks gone without fills, and the close
    would open the reverse position."""
    placer, old, p = await close_fixture()
    tp = native_tp(placer, old)
    wrapper = IB().wrapper  # broker messages go through ib_async's own handlers
    wrapper.trades[(wrapper.clientId, tp.order.orderId)] = tp

    def cancel(order):
        tp.orderStatus.status = "PendingCancel"  # what IB.cancelOrder sets
        wrapper.error(
            order.orderId,
            10148,
            f"OrderId {order.orderId} that needs to be cancelled cannot be cancelled, "
            "state: Filled.",
            "",
        )

    placer.ib.reqAllOpenOrdersAsync.side_effect = [[tp], []]  # filled: no longer open
    placer.ib.cancelOrder.side_effect = cancel

    with pytest.raises(RollBlocked):
        await submit_prepared_order(placer, old, p, timeout=0.05)
    placer.ib.placeOrder.assert_not_called()


async def test_prior_confirmed_cancel_allows_submit_but_foreign_order_cannot_be_cancelled():
    placer, old, p = await close_fixture()
    foreign = native_tp(placer, old, ref="External")
    # BUY original short put in our close, SELL the same option in external order.
    foreign.contract.comboLegs = [
        ComboLeg(conId=p.contract.comboLegs[0].conId, ratio=1, action="BUY")
    ]
    placer.ib.reqAllOpenOrdersAsync.return_value = [foreign]
    with pytest.raises(RollBlocked, match="Conflicting"):
        await submit_prepared_order(placer, old, p, tp_cancelled_id="9")
    placer.ib.cancelOrder.assert_not_called()
    placer.ib.placeOrder.assert_not_called()
    placer.ib.reqAllOpenOrdersAsync.return_value = []
    await submit_prepared_order(placer, old, p, tp_cancelled_id="9")
    placer.ib.placeOrder.assert_called_once()


def cached_tp(old, order_id, status="Cancelled", filled=0):
    """One take-profit attempt of the lot as the socket session remembers it."""
    order = LimitOrder(
        "SELL",
        old.contracts,
        -1,
        orderId=order_id,
        clientId=55,
        orderRef=f"TastyAgent_TP_{old.id}_{order_id}",
        account="paper",
    )
    return Trade(
        Contract(secType="BAG", symbol=old.symbol),
        order,
        OrderStatus(status=status, filled=filled),
    )


async def unprotected_close_fixture(*cached):
    """A lot with no take-profit on record: IB rejected every attempt."""
    placer, old, p = await close_fixture()
    old.tp_order_id = None
    placer.ib.trades.return_value = [cached_tp(old, *args) for args in cached]
    return placer, old, p


async def test_rejected_take_profits_left_in_the_cache_do_not_block_the_close():
    placer, old, p = await unprotected_close_fixture((5896,), (5918,), (5931,))
    await submit_prepared_order(placer, old, p)
    placer.ib.cancelOrder.assert_not_called()
    placer.ib.placeOrder.assert_called_once_with(p.contract, p.order)


async def test_executed_take_profit_among_rejected_ones_blocks_as_executed():
    placer, old, p = await unprotected_close_fixture((5896,), (5918, "Filled", 1))
    with pytest.raises(RollBlocked, match="executions"):
        await submit_prepared_order(placer, old, p)
    placer.ib.placeOrder.assert_not_called()


async def test_partly_filled_cancelled_take_profit_among_rejected_ones_blocks():
    placer, old, p = await unprotected_close_fixture((5896,), (5918, "Cancelled", 0.5))
    with pytest.raises(RollBlocked, match="executions"):
        await submit_prepared_order(placer, old, p)
    placer.ib.placeOrder.assert_not_called()


async def test_unconfirmed_take_profit_among_rejected_ones_blocks_as_unconfirmed():
    placer, old, p = await unprotected_close_fixture((5896,), (5918, "Submitted"))
    with pytest.raises(RollBlocked, match="not confirmed"):
        await submit_prepared_order(placer, old, p)
    placer.ib.placeOrder.assert_not_called()


async def test_several_undecided_cached_take_profits_still_need_reconciliation():
    placer, old, p = await unprotected_close_fixture(
        (5896,), (5918, "Submitted"), (5931, "PendingCancel")
    )
    with pytest.raises(RollBlocked, match="Multiple take-profit"):
        await submit_prepared_order(placer, old, p)
    placer.ib.placeOrder.assert_not_called()


@pytest.mark.parametrize("status", ["Inactive", "Cancelled", "ApiCancelled"])
@pytest.mark.parametrize("attempts", [1, 3])
async def test_take_profits_ib_rejected_do_not_block_whatever_status_they_end_in(
    status, attempts
):
    # IB reports a rejected order as Inactive; ib_async alone marks it Cancelled.
    rejected = [(5896 + n, status) for n in range(attempts)]
    placer, old, p = await unprotected_close_fixture(*rejected)
    await submit_prepared_order(placer, old, p)
    placer.ib.placeOrder.assert_called_once_with(p.contract, p.order)


async def test_the_take_profit_on_record_must_be_confirmed_cancelled_not_inactive():
    placer, old, p = await close_fixture()
    placer.ib.trades.return_value = [native_tp(placer, old, status="Inactive")]
    with pytest.raises(RollBlocked, match="not confirmed"):
        await submit_prepared_order(placer, old, p)
    placer.ib.placeOrder.assert_not_called()


async def test_a_single_executed_take_profit_blocks_a_lot_without_one_on_record():
    placer, old, p = await unprotected_close_fixture((5896, "Cancelled", 0.5))
    with pytest.raises(RollBlocked, match="executions"):
        await submit_prepared_order(placer, old, p)
    placer.ib.placeOrder.assert_not_called()


def sibling_order(p, ref="TastyAgent_TP_7_abc", client_id=55, order_id=77):
    """Another lot's working order that sells the option this close buys back."""
    order = LimitOrder(
        "SELL", 1, -1, orderId=order_id, clientId=client_id, orderRef=ref, account="paper"
    )
    bought_back = p.contract.comboLegs[0].conId
    contract = Contract(
        secType="BAG",
        symbol="AVGO",
        comboLegs=[ComboLeg(conId=bought_back, ratio=1, action="BUY")],
    )
    return Trade(contract, order, OrderStatus(status="Submitted", filled=0))


def confirm_cancels(placer, *orders):
    """Let the test broker confirm each cancel and drop the order from its book."""
    book = list(orders)
    placer.ib.reqAllOpenOrdersAsync.side_effect = lambda: list(book)

    def cancel(order):
        cancelled = next(t for t in book if t.order is order)
        cancelled.orderStatus.status = "Cancelled"
        book.remove(cancelled)

    placer.ib.cancelOrder.side_effect = cancel


async def test_other_lots_take_profit_in_the_way_is_suspended_before_the_close():
    placer, old, p = await close_fixture()
    own, sibling = native_tp(placer, old), sibling_order(p)
    confirm_cancels(placer, own, sibling)
    suspended = []

    await submit_prepared_order(
        placer, old, p, on_sibling_tp_cancelled=suspended.append
    )

    cancelled = [call.args[0] for call in placer.ib.cancelOrder.call_args_list]
    assert cancelled == [sibling.order, own.order]
    assert suspended == [sibling]
    placer.ib.placeOrder.assert_called_once_with(p.contract, p.order)


async def test_close_is_not_sent_while_the_other_lots_cancel_is_unconfirmed():
    placer, old, p = await close_fixture()
    old.tp_order_id = None
    placer.ib.reqAllOpenOrdersAsync.return_value = [sibling_order(p)]
    suspended = []

    with pytest.raises(RollBlocked, match="another lot"):
        await submit_prepared_order(
            placer, old, p, timeout=0.005, on_sibling_tp_cancelled=suspended.append
        )

    placer.ib.cancelOrder.assert_called_once()
    assert suspended == []
    placer.ib.placeOrder.assert_not_called()


async def test_other_lots_take_profit_filling_during_the_cancel_stops_the_close():
    placer, old, p = await close_fixture()
    old.tp_order_id = None
    sibling = sibling_order(p)
    placer.ib.reqAllOpenOrdersAsync.return_value = [sibling]
    placer.ib.cancelOrder.side_effect = lambda _: setattr(
        sibling.orderStatus, "filled", 1
    )

    with pytest.raises(RollBlocked, match="another lot"):
        await submit_prepared_order(placer, old, p, timeout=0.005)

    placer.ib.placeOrder.assert_not_called()


@pytest.mark.parametrize(
    "ref,client_id",
    [
        ("TastyAgent_CLOSE_7_abc", 55),  # another lot's own exit must run its course
        ("TastyAgent_TP_7_abc", 56),  # placed by a client we cannot cancel for
        ("TomCopy_7", 55),  # not a take-profit of ours
    ],
)
async def test_only_our_own_take_profits_are_suspended(ref, client_id):
    placer, old, p = await close_fixture()
    old.tp_order_id = None
    placer.ib.reqAllOpenOrdersAsync.return_value = [sibling_order(p, ref, client_id)]

    with pytest.raises(RollBlocked, match="Conflicting"):
        await submit_prepared_order(placer, old, p)

    placer.ib.cancelOrder.assert_not_called()
    placer.ib.placeOrder.assert_not_called()


async def test_own_take_profit_is_kept_when_the_other_lots_cancel_is_unconfirmed():
    placer, old, p = await close_fixture()
    own, sibling = native_tp(placer, old), sibling_order(p)
    placer.ib.reqAllOpenOrdersAsync.return_value = [own, sibling]

    with pytest.raises(RollBlocked, match="another lot"):
        await submit_prepared_order(placer, old, p, timeout=0.005)

    placer.ib.cancelOrder.assert_called_once_with(sibling.order)
    assert own.orderStatus.status == "Submitted"
    placer.ib.placeOrder.assert_not_called()


async def test_a_confirmed_cancel_is_reported_even_when_another_one_fails():
    placer, old, p = await close_fixture()
    old.tp_order_id = None
    prompt, slow = sibling_order(p, order_id=77), sibling_order(p, order_id=78)
    placer.ib.reqAllOpenOrdersAsync.return_value = [prompt, slow]

    def cancel(order):
        if order is prompt.order:
            prompt.orderStatus.status = "Cancelled"

    placer.ib.cancelOrder.side_effect = cancel
    reported = []

    with pytest.raises(RollBlocked, match="another lot"):
        await submit_prepared_order(
            placer, old, p, timeout=0.005, on_sibling_tp_cancelled=reported.append
        )

    assert reported == [prompt]
    placer.ib.placeOrder.assert_not_called()


async def test_a_take_profit_of_a_lot_the_cycle_does_not_manage_is_not_suspended():
    placer, old, p = await close_fixture()
    old.tp_order_id = None
    placer.ib.reqAllOpenOrdersAsync.return_value = [sibling_order(p)]

    with pytest.raises(RollBlocked, match="Conflicting"):
        await submit_prepared_order(placer, old, p, may_suspend=lambda _: False)

    placer.ib.cancelOrder.assert_not_called()
    placer.ib.placeOrder.assert_not_called()


async def test_cancel_take_profit_returns_the_order_once_ib_confirms():
    placer, old, _ = await close_fixture()
    tp = native_tp(placer, old)
    confirm_cancels(placer, tp)

    assert await cancel_take_profit(placer, old, "paper") is tp
    placer.ib.cancelOrder.assert_called_once_with(tp.order)


async def test_cancel_take_profit_without_a_working_one_cancels_nothing():
    placer, old, _ = await close_fixture()

    assert await cancel_take_profit(placer, old, "paper") is None
    placer.ib.cancelOrder.assert_not_called()


async def test_cancel_take_profit_reports_an_unconfirmed_cancel():
    placer, old, _ = await close_fixture()
    placer.ib.reqAllOpenOrdersAsync.return_value = [native_tp(placer, old)]

    with pytest.raises(RollBlocked, match="unconfirmed"):
        await cancel_take_profit(placer, old, "paper", timeout=0.005)


async def test_cancel_take_profit_returns_one_that_fills_instead():
    placer, old, _ = await close_fixture()
    tp = native_tp(placer, old)
    placer.ib.reqAllOpenOrdersAsync.return_value = [tp]
    placer.ib.cancelOrder.side_effect = lambda _: setattr(
        tp.orderStatus, "status", "Filled"
    )

    assert await cancel_take_profit(placer, old, "paper") is tp


async def test_invalid_price_and_noop_and_out_with_too_many_legs_are_rejected_before_cancel():
    placer, _ = fake_placer()
    old = position("NVDA", [130, 125, 155, 160])
    target = position("NVDA", [130, 125, 155, 160])
    target.net_credit = 500
    with pytest.raises(RollBlocked, match="positive net credit"):
        await prepare_roll_order(placer, old, target, 501, order_ref="r1")
    with pytest.raises(RollBlocked, match="identical"):
        await prepare_roll_order(placer, old, target, 490, order_ref="r2")
    target.legs = position("NVDA", [130, 125, 155, 160], expiry=date(2027, 1, 15)).legs
    with pytest.raises(UnsupportedRoll, match="8 option legs"):
        await prepare_roll_order(placer, old, target, 490, order_ref="r3")
    old.legs = old.legs[:2]
    target.legs = target.legs[:2]
    prepared = await prepare_roll_order(placer, old, target, 490, order_ref="r4")
    assert len(prepared.contract.comboLegs) == 4
    placer.ib.cancelOrder.assert_not_called()


async def test_new_tp_identity_rejects_same_client_id_with_another_reference():
    placer, old, prepared = await close_fixture()
    tp = native_tp(placer, old, ref="TastyAgent_tp_abc")
    placer.ib.reqAllOpenOrdersAsync.return_value = [tp]
    with pytest.raises(RollBlocked):
        await submit_prepared_order(
            placer, old, prepared, tp_order_ref="TastyAgent_tp_def"
        )
    placer.ib.cancelOrder.assert_not_called()
    placer.ib.reqAllOpenOrdersAsync.side_effect = [[tp], []]
    placer.ib.cancelOrder.side_effect = lambda _: setattr(
        tp.orderStatus, "status", "Cancelled"
    )
    await submit_prepared_order(placer, old, prepared, tp_order_ref="TastyAgent_tp_abc")
    placer.ib.cancelOrder.assert_called_once_with(tp.order)


async def test_acknowledged_close_is_a_positive_debit_for_short_single_leg():
    placer, _ = fake_placer()
    old = position("IBIT", [35, 34, 39, 40], units=3)
    old.legs = old.legs[:1]
    prepared = await prepare_close_order(placer, old, 150, order_ref="close")
    assert prepared.contract.secType == "OPT"
    assert (
        prepared.order.action,
        prepared.order.totalQuantity,
        prepared.order.lmtPrice,
    ) == ("BUY", 3, 0.50)


def _ic_candidate(symbol: str, strikes: tuple[float, float, float, float], credit: float):
    expiry = date(2027, 1, 15)
    legs = (
        Leg(OptionType.PUT, strikes[0], expiry, Action.SELL_TO_OPEN, 1),
        Leg(OptionType.PUT, strikes[1], expiry, Action.BUY_TO_OPEN, 1),
        Leg(OptionType.CALL, strikes[2], expiry, Action.SELL_TO_OPEN, 1),
        Leg(OptionType.CALL, strikes[3], expiry, Action.BUY_TO_OPEN, 1),
    )
    return make_candidate(
        symbol=symbol,
        strategy=Strategy.IRON_CONDOR,
        legs=legs,
        net_credit=credit,
        max_profit=credit,
        max_loss=1000.0 - credit,
        buying_power_reduction=1000.0 - credit,
    )


def test_roll_walk_credits_steps_from_mid_to_ninety_percent_floor():
    cand = _ic_candidate("NVDA", (145, 135, 165, 170), credit=350.0)
    rungs = roll_walk_credits(cand, exit_debit_total=275.0, contracts=1, walk_step=0.03)
    assert rungs == [Decimal("0.75"), Decimal("0.72"), Decimal("0.69"), Decimal("0.68")]


async def test_walk_roll_order_steps_to_floor_and_releases_management_slot_on_no_fill():
    ledger = Ledger(in_memory_session())
    orig_cand = _ic_candidate("NVDA", (145, 135, 170, 175), credit=415.0)
    target_cand = _ic_candidate("NVDA", (145, 135, 165, 170), credit=350.0)
    trade = ledger.record_planned(orig_cand, 1, "open ic", TradingMode.SANDBOX)
    trade.execution_verified = True
    trade.tp_order_id = "9"
    ledger.mark_open(trade)
    ledger.s.commit()

    placer, _ = fake_placer()
    placer.walk_step = 0.03
    placer.walk_interval = 0
    placer.execution_wait = 0.0
    placer.ib.fills.return_value = []

    tp = native_tp(placer, trade, ref=f"TastyAgent_TP_{trade.id}")
    tp_live = [tp]
    placed_orders = []

    def open_orders():
        return list(tp_live)

    placer.ib.reqAllOpenOrdersAsync = AsyncMock(side_effect=open_orders)

    def place(contract, order):
        order.orderId = 500 + len(placed_orders)
        order.permId = 8000 + order.orderId
        bt = SimpleNamespace(
            contract=contract,
            order=order,
            orderStatus=OrderStatus(status="Submitted", filled=0),
            fills=[],
            log=[],
        )
        placed_orders.append(bt)
        return bt

    def cancel(order):
        if order.orderId == tp.order.orderId:
            tp.orderStatus.status = "Cancelled"
            tp_live.clear()
            return
        for bt in placed_orders:
            if bt.order.orderId == order.orderId:
                bt.orderStatus.status = "Cancelled"

    placer.ib.placeOrder.side_effect = place
    placer.ib.cancelOrder.side_effect = cancel

    with pytest.raises(RollBlocked, match=r"No roll fill at minimum credit \$0\.68"):
        await walk_roll_order(
            ledger,
            placer,
            trade,
            target_cand,
            exit_debit_total=275.0,
            reason="untested",
            account="paper",
            mode=TradingMode.SANDBOX,
        )

    assert [bt.order.lmtPrice for bt in placed_orders] == [-0.75, -0.72, -0.69, -0.68]
    assert trade.tp_order_id is None
    intents = list(ledger.s.scalars(select(ExecutionOrder).order_by(ExecutionOrder.id)))
    assert len(intents) == 4
    assert all(i.terminal and i.status == "Cancelled" and i.management_slot is None for i in intents)
    assert pending_order(ledger, trade.id) is None


async def test_walk_roll_order_settles_when_an_intermediate_rung_fills():
    ledger = Ledger(in_memory_session())
    orig_cand = _ic_candidate("NVDA", (145, 135, 170, 175), credit=415.0)
    target_cand = _ic_candidate("NVDA", (145, 135, 165, 170), credit=350.0)
    trade = ledger.record_planned(orig_cand, 1, "open ic", TradingMode.SANDBOX)
    trade.execution_verified = True
    ledger.mark_open(trade)
    ledger.s.commit()

    placer, opts = fake_placer()
    placer.walk_step = 0.03
    placer.walk_interval = 0
    placer.execution_wait = 0.1
    placer.ib.fills.return_value = []
    placed_orders = []

    def place(contract, order):
        order.orderId = 600 + len(placed_orders)
        order.permId = 9000 + order.orderId
        is_second = len(placed_orders) == 1
        bt = SimpleNamespace(
            contract=contract,
            order=order,
            orderStatus=OrderStatus(
                status="Filled" if is_second else "Submitted",
                filled=1 if is_second else 0,
            ),
            fills=[],
            log=[],
        )
        if is_second:
            now = datetime.now(UTC)
            exec_obj = Execution(
                execId="roll-fill-bag",
                acctNumber="paper",
                permId=order.permId,
                orderRef=order.orderRef,
                shares=1,
                side="BOT",
                price=-0.72,
                time=now,
            )
            bt.fills.append(
                Fill(
                    contract,
                    exec_obj,
                    CommissionReport(execId=exec_obj.execId, commission=1.50, currency="USD"),
                    now,
                )
            )
        placed_orders.append(bt)
        return bt

    placer.ib.placeOrder.side_effect = place
    placer.ib.cancelOrder.side_effect = lambda o: setattr(
        placed_orders[-1].orderStatus, "status", "Cancelled"
    )

    filled_ref = await walk_roll_order(
        ledger,
        placer,
        trade,
        target_cand,
        exit_debit_total=275.0,
        reason="untested",
        account="paper",
        mode=TradingMode.SANDBOX,
    )

    assert [bt.order.lmtPrice for bt in placed_orders] == [-0.75, -0.72]
    assert filled_ref == placed_orders[1].order.orderRef
    assert pending_order(ledger, trade.id) is None
    assert trade.status is TradeStatus.CLOSED and trade.basis_transferred
    open_lots = ledger.open_trades()
    assert len(open_lots) == 1 and open_lots[0].id != trade.id
    assert open_lots[0].entry_credit == 415.0 + 72.0


async def test_walk_roll_order_stops_without_stacking_when_cancel_unconfirmed():
    ledger = Ledger(in_memory_session())
    orig_cand = _ic_candidate("NVDA", (145, 135, 170, 175), credit=415.0)
    target_cand = _ic_candidate("NVDA", (145, 135, 165, 170), credit=350.0)
    trade = ledger.record_planned(orig_cand, 1, "open ic", TradingMode.SANDBOX)
    trade.execution_verified = True
    ledger.mark_open(trade)
    ledger.s.commit()

    placer, _ = fake_placer()
    placer.walk_step = 0.03
    placer.walk_interval = 0
    placer.ib.fills.return_value = []
    placed = []

    def place(contract, order):
        order.orderId = 700 + len(placed)
        order.permId = 9500 + order.orderId
        bt = SimpleNamespace(
            contract=contract,
            order=order,
            orderStatus=OrderStatus(status="Submitted", filled=0),
            fills=[],
            log=[],
        )
        placed.append(bt)
        return bt

    placer.ib.placeOrder.side_effect = place

    with pytest.raises(RollBlocked, match="cancellation unconfirmed"):
        await walk_roll_order(
            ledger,
            placer,
            trade,
            target_cand,
            exit_debit_total=275.0,
            reason="untested",
            account="paper",
            mode=TradingMode.SANDBOX,
            cancel_timeout=0.02,
        )

    assert len(placed) == 1
    assert pending_order(ledger, trade.id) is not None


async def test_walk_roll_order_stops_when_market_closes_mid_walk(monkeypatch):
    ledger = Ledger(in_memory_session())
    orig_cand = _ic_candidate("NVDA", (145, 135, 170, 175), credit=415.0)
    target_cand = _ic_candidate("NVDA", (145, 135, 165, 170), credit=350.0)
    trade = ledger.record_planned(orig_cand, 1, "open ic", TradingMode.SANDBOX)
    trade.execution_verified = True
    ledger.mark_open(trade)
    ledger.s.commit()

    placer, _ = fake_placer()
    placer.walk_step = 0.03
    placer.walk_interval = 0
    placer.ib.fills.return_value = []
    placed = []

    def place(contract, order):
        order.orderId = 750 + len(placed)
        order.permId = 9600 + order.orderId
        bt = SimpleNamespace(
            contract=contract,
            order=order,
            orderStatus=OrderStatus(status="Submitted", filled=0),
            fills=[],
            log=[],
        )
        placed.append(bt)
        return bt

    def cancel(order):
        placed[-1].orderStatus.status = "Cancelled"
        monkeypatch.setattr(roll_orders, "is_market_open", lambda: False)

    placer.ib.placeOrder.side_effect = place
    placer.ib.cancelOrder.side_effect = cancel

    with pytest.raises(RollBlocked, match="Market closed during the roll walk"):
        await walk_roll_order(
            ledger,
            placer,
            trade,
            target_cand,
            exit_debit_total=275.0,
            reason="untested",
            account="paper",
            mode=TradingMode.SANDBOX,
        )

    assert len(placed) == 1
    assert pending_order(ledger, trade.id) is None

