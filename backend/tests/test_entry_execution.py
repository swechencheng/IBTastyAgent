"""Broker callbacks, delayed fills and the limit-price boundary on opening orders."""

import asyncio
from datetime import UTC, datetime, timezone
from types import SimpleNamespace

import pytest
from ib_async import (
    IB,
    CommissionReport,
    Execution,
    Fill,
    LimitOrder,
    Option,
    OrderStatus,
)
from ib_async import Trade as BrokerTrade
from sqlalchemy import select

from tastyagent.config import TradingMode
from tastyagent.db.models import ExecutionOrder, TradeEvent, TradeStatus
from tastyagent.db.session import (
    in_memory_session,
    init_db,
    make_engine,
    session_factory,
)
from tastyagent.execution.entry_watch import ENTRY_CHECK_AFTER
from tastyagent.execution.executor import Executor
from tastyagent.execution.reconciliation import (
    bind_order,
    broker_account,
    prepare_order,
    reconcile_broker_activity,
)
from tastyagent.execution.tp_suspension import resume, suspend
from tastyagent.ibkr import placer as placer_module
from tastyagent.ibkr.placer import IBKRPlacer
from tastyagent.models import Action, OptionType, Strategy
from tastyagent.portfolio.ledger import Ledger
from tastyagent.settings import MAX_WALK_INTERVAL_SECONDS
from tastyagent.strategy.sizing import effective_buying_power

from .conftest import make_candidate, make_leg

pytest_plugins = ("tests.test_ibkr_placer",)


def setup_lot(session=None):
    ledger = Ledger(session or in_memory_session())
    lots = make_candidate(
        symbol="SPY",
        strategy=Strategy.CALL_CREDIT_SPREAD,
        legs=(
            make_leg(OptionType.CALL, 100, Action.SELL_TO_OPEN),
            make_leg(OptionType.CALL, 105, Action.BUY_TO_OPEN),
        ),
        net_credit=105.5,
        max_profit=105.5,
        buying_power_reduction=394.5,
    )
    trade = ledger.record_planned(lots, 2, "test", TradingMode.SANDBOX)
    assert trade.buying_power == 800.0
    return ledger, trade


def mock_submissions(client):
    orders = []

    def place(contract, order):
        order.orderId = 100 + len(orders)
        order.permId = 1000 + order.orderId
        submitted = SimpleNamespace(
            contract=contract,
            order=order,
            orderStatus=OrderStatus(status="Submitted", filled=0),
            fills=[],
        )
        orders.append(submitted)
        return submitted

    client.trading_ib.placeOrder.side_effect = place
    return orders


async def test_walk_last_limit_is_rounded_up_and_canceled(mock_client):
    ledger, trade = setup_lot()
    orders = mock_submissions(mock_client)

    def cancel(order):
        assert orders[-1].order == order
        orders[-1].orderStatus.status = "Cancelled"

    mock_client.trading_ib.cancelOrder.side_effect = cancel
    placer = IBKRPlacer(
        mock_client,
        walk_interval=0,
        walk_step=0.10,
        index_call_min_credit_width_ratio=0.201,
    )
    out = await Executor(ledger, TradingMode.SANDBOX, placer)._place(trade)
    assert out.action == "error"
    assert [t.order.lmtPrice for t in orders] == [-1.05, -1.01]
    assert len({t.order.orderRef for t in orders}) == 2
    assert trade.status == TradeStatus.CANCELED
    assert all(t.terminal for t in ledger.s.scalars(select(ExecutionOrder)))


@pytest.mark.parametrize("quantity", [0, 1, 2])
async def test_fill_racing_cancel_requires_execution_before_open(mock_client, quantity):
    ledger, trade = setup_lot()
    orders = mock_submissions(mock_client)

    def cancel(order):
        t = orders[-1]
        t.orderStatus.status = "Cancelled" if quantity == 1 else "Filled"
        t.orderStatus.filled = quantity or 2
        t.orderStatus.avgFillPrice = -1.05
        if quantity:
            now = datetime.now(timezone.utc)
            e = Execution(
                execId="execution-1",
                acctNumber=order.account,
                permId=order.permId,
                orderRef=order.orderRef,
                shares=quantity,
                side="BOT",
                price=-1.05,
                time=now,
            )
            t.fills.append(
                Fill(
                    t.contract,
                    e,
                    CommissionReport(execId=e.execId, commission=0.5, currency="USD"),
                    now,
                )
            )

    mock_client.trading_ib.cancelOrder.side_effect = cancel
    placer = IBKRPlacer(mock_client, walk_interval=0, execution_wait=0)
    result = await Executor(ledger, TradingMode.SANDBOX, placer)._place(trade)
    if quantity == 0:
        assert result.action == "error"
        assert trade.status == TradeStatus.WORKING
        assert len(orders) == 1
        return
    assert result.action == "placed"
    assert trade.status == TradeStatus.OPEN
    assert trade.contracts == quantity
    assert trade.entry_credit == 105 * quantity
    assert trade.entry_commission == 0.5
    assert effective_buying_power(trade) == 395 * quantity
    assert len(orders) == 2
    assert orders[-1].order.totalQuantity == quantity
    assert orders[-1].order.orderRef.startswith("TastyAgent_TP_")
    assert await placer.attach_take_profit(trade) == str(orders[-1].order.orderId)
    assert len(orders) == 2


async def test_refused_cancel_never_stacks_a_second_entry(mock_client):
    """IB can refuse a cancel (161, or 10148 "state: PendingCancel") and keep working
    the order. The walk may price again only once IB reports the old order cancelled;
    on a false Cancelled both orders can fill (xiaoxiao_opt_strat, 2026-11-24).
    """
    ledger, trade = setup_lot()
    wrapper = IB().wrapper  # broker messages go through ib_async's own handlers
    working_at_ib: dict[int, bool] = {}
    stacked: list[int] = []
    orders = []

    def confirm(order_id):
        working_at_ib[order_id] = False
        wrapper.orderStatus(
            order_id, "Cancelled", 0.0, 2.0, 0.0, 1000 + order_id, 0, 0.0,
            wrapper.clientId, "",
        )

    def place(contract, order):
        stacked.extend(i for i, working in working_at_ib.items() if working)
        order.orderId = 100 + len(orders)
        order.permId = 1000 + order.orderId
        placed = BrokerTrade(
            contract, order, OrderStatus(orderId=order.orderId, status="Submitted")
        )
        wrapper.trades[(wrapper.clientId, order.orderId)] = placed
        working_at_ib[order.orderId] = True
        orders.append(placed)
        return placed

    def cancel(order):
        if order.orderId != 100:
            confirm(order.orderId)
            return
        orders[0].orderStatus.status = "PendingCancel"  # what IB.cancelOrder sets
        wrapper.error(
            100,
            161,
            "Cancel attempted when order is not in a cancellable state.  Order permId =1100",
            "",
        )
        asyncio.get_running_loop().call_later(0.3, confirm, 100)

    mock_client.trading_ib.placeOrder.side_effect = place
    mock_client.trading_ib.cancelOrder.side_effect = cancel
    placer = IBKRPlacer(
        mock_client,
        walk_interval=0,
        walk_step=0.10,
        index_call_min_credit_width_ratio=0.201,
    )

    out = await Executor(ledger, TradingMode.SANDBOX, placer)._place(trade)

    assert stacked == []
    assert [t.order.lmtPrice for t in orders] == [-1.05, -1.01]
    assert out.action == "error"
    assert trade.status == TradeStatus.CANCELED


def test_walk_step_ends_well_before_the_orphan_check():
    # A step works one interval, waits for the cancel, and notices it an interval on.
    step = 2 * MAX_WALK_INTERVAL_SECONDS + placer_module.CANCEL_CONFIRM_TIMEOUT_SECONDS
    assert step < ENTRY_CHECK_AFTER.total_seconds() / 2


async def test_walk_stops_when_ib_does_not_confirm_the_cancel_in_time(
    mock_client, monkeypatch
):
    """Past the deadline the walk leaves the order to reconciliation; it never prices
    a second order next to one IB may still be working."""
    monkeypatch.setattr(placer_module, "CANCEL_CONFIRM_TIMEOUT_SECONDS", 0.2)
    ledger, trade = setup_lot()
    orders = mock_submissions(mock_client)
    late_confirmations = []

    def cancel(order):
        orders[-1].orderStatus.status = "PendingCancel"
        late_confirmations.append(
            asyncio.get_running_loop().call_later(
                1.0, setattr, orders[-1].orderStatus, "status", "Cancelled"
            )
        )

    mock_client.trading_ib.cancelOrder.side_effect = cancel
    placer = IBKRPlacer(mock_client, walk_interval=0)

    out = await Executor(ledger, TradingMode.SANDBOX, placer)._place(trade)
    for handle in late_confirmations:
        handle.cancel()

    assert out.action == "error"
    assert len(orders) == 1
    assert trade.status == TradeStatus.WORKING


async def test_unacknowledged_tp_is_never_submitted_twice(mock_client):
    ledger, trade = setup_lot()
    trade.execution_verified = True
    ledger.mark_open(trade)

    def disconnect(*_):
        raise ConnectionError("connection lost after send")

    mock_client.trading_ib.placeOrder.side_effect = disconnect
    placer = IBKRPlacer(mock_client, walk_interval=0)
    with pytest.raises(ConnectionError):
        await placer.attach_take_profit(trade)
    assert await placer.attach_take_profit(trade) is None
    assert mock_client.trading_ib.placeOrder.call_count == 1


# conId the test broker gives the 100 call the lot is short; its exit buys it back.
SHORT_CALL = 10001


def number_contracts(client):
    """Let qualification give each option a conId: its strike in cents, calls odd."""

    async def qualify(*contracts):
        for c in contracts:
            c.conId = int(c.strike * 100) + (c.right == "C")
        return list(contracts)

    client.trading_ib.qualifyContractsAsync.side_effect = qualify


def resting(client, con_id, action, order_id=2781):
    """Another lot's order that already works one of the contracts."""
    order = LimitOrder(
        action,
        1,
        1.0,
        orderId=order_id,
        clientId=55,
        orderRef=f"TastyAgent_TP_56_{order_id}",
        account=broker_account(client),
    )
    return BrokerTrade(Option(conId=con_id), order, OrderStatus(status="Submitted"))


def open_lot_awaiting_take_profit(client):
    ledger, trade = setup_lot()
    trade.execution_verified = True
    ledger.mark_open(trade)
    number_contracts(client)
    return ledger, trade, mock_submissions(client)


def blocked_events(ledger):
    return [
        e.detail
        for e in ledger.s.scalars(
            select(TradeEvent)
            .where(TradeEvent.kind == "tp_blocked")
            .order_by(TradeEvent.id)
        )
    ]


async def test_take_profit_is_not_sent_against_an_opposite_working_order(mock_client):
    ledger, trade, orders = open_lot_awaiting_take_profit(mock_client)
    mock_client.trading_ib.reqAllOpenOrdersAsync.return_value = [
        resting(mock_client, SHORT_CALL, "SELL")
    ]
    placer = IBKRPlacer(mock_client, walk_interval=0)

    assert await placer.attach_take_profit(trade) is None

    assert orders == []
    assert trade.tp_order_id is None
    assert ledger.s.scalars(select(ExecutionOrder)).all() == []
    (detail,) = blocked_events(ledger)
    assert "2781" in detail


async def test_take_profit_conflict_is_reported_once_per_opposing_order(mock_client):
    ledger, trade, _ = open_lot_awaiting_take_profit(mock_client)
    ib = mock_client.trading_ib
    ib.reqAllOpenOrdersAsync.return_value = [resting(mock_client, SHORT_CALL, "SELL")]
    placer = IBKRPlacer(mock_client, walk_interval=0)

    await placer.attach_take_profit(trade)
    await placer.attach_take_profit(trade)
    ib.reqAllOpenOrdersAsync.return_value = [
        resting(mock_client, SHORT_CALL, "SELL", order_id=2999)
    ]
    await placer.attach_take_profit(trade)

    first, second = blocked_events(ledger)
    assert "2781" in first and "2999" in second


async def test_take_profit_rests_next_to_a_working_order_on_the_same_side(mock_client):
    ledger, trade, orders = open_lot_awaiting_take_profit(mock_client)
    mock_client.trading_ib.reqAllOpenOrdersAsync.return_value = [
        resting(mock_client, SHORT_CALL, "BUY")
    ]
    placer = IBKRPlacer(mock_client, walk_interval=0)

    assert await placer.attach_take_profit(trade) == str(orders[-1].order.orderId)
    assert blocked_events(ledger) == []


async def test_take_profit_is_sent_when_working_orders_cannot_be_listed(mock_client):
    _, trade, orders = open_lot_awaiting_take_profit(mock_client)
    mock_client.trading_ib.reqAllOpenOrdersAsync.side_effect = ConnectionError("down")
    placer = IBKRPlacer(mock_client, walk_interval=0)

    assert await placer.attach_take_profit(trade) == str(orders[-1].order.orderId)


async def test_take_profit_is_not_attached_while_the_operator_holds_it(mock_client):
    ledger, trade, orders = open_lot_awaiting_take_profit(mock_client)
    suspend(ledger, trade, 15)
    placer = IBKRPlacer(mock_client, walk_interval=0)

    assert await placer.attach_take_profit(trade) is None
    assert orders == []

    resume(ledger, trade)
    assert await placer.attach_take_profit(trade) == str(orders[-1].order.orderId)


async def test_entry_is_not_walked_against_an_opposite_working_order(mock_client):
    ledger, trade = setup_lot()
    orders = mock_submissions(mock_client)
    number_contracts(mock_client)
    # Another lot's take-profit buys back the 100 call this entry would sell.
    mock_client.trading_ib.reqAllOpenOrdersAsync.return_value = [
        resting(mock_client, SHORT_CALL, "BUY")
    ]
    placer = IBKRPlacer(mock_client, walk_interval=0)

    out = await Executor(ledger, TradingMode.SANDBOX, placer)._place(trade)

    assert out.action == "error" and "2781" in out.detail
    assert orders == []
    assert trade.status is not TradeStatus.OPEN


def execution_of(placed, quantity, exec_id="execution-late"):
    now = datetime.now(UTC)
    e = Execution(
        execId=exec_id,
        acctNumber=placed.order.account,
        permId=placed.order.permId,
        orderRef=placed.order.orderRef,
        shares=quantity,
        side="BOT",
        price=-1.05,
        time=now,
    )
    report = CommissionReport(execId=exec_id, commission=0.5, currency="USD")
    return Fill(placed.contract, e, report, now)


async def test_entry_waits_for_executions_that_trail_the_filled_status(mock_client):
    # Arrange: IB reports the entry Filled before it delivers the execution details.
    ledger, trade = setup_lot()
    orders = mock_submissions(mock_client)
    submit = mock_client.trading_ib.placeOrder.side_effect
    loop = asyncio.get_running_loop()

    def fill_entry_with_late_executions(contract, order):
        placed = submit(contract, order)
        if len(orders) == 1:
            placed.orderStatus = OrderStatus(
                status="Filled", filled=2, avgFillPrice=-1.05
            )
            loop.call_later(0.3, placed.fills.append, execution_of(placed, 2))
        return placed

    mock_client.trading_ib.placeOrder.side_effect = fill_entry_with_late_executions
    placer = IBKRPlacer(mock_client, walk_interval=0)

    # Act
    result = await Executor(ledger, TradingMode.SANDBOX, placer)._place(trade)

    # Assert
    assert result.action == "placed"
    assert trade.status == TradeStatus.OPEN
    assert trade.contracts == 2
    assert orders[-1].order.orderRef.startswith("TastyAgent_TP_")
    events = ledger.s.execute(
        select(TradeEvent.kind, TradeEvent.detail).where(
            TradeEvent.trade_id == trade.id
        )
    ).all()
    assert [kind for kind, _ in events].count("open") == 1
    assert not any("placement error" in detail for _, detail in events)
    entry = ledger.s.scalar(
        select(ExecutionOrder).where(
            ExecutionOrder.trade_id == trade.id, ExecutionOrder.kind == "entry"
        )
    )
    assert entry.terminal and entry.applied == 2


async def test_fill_check_sees_a_lot_the_background_sync_already_applied(
    tmp_path, mock_client
):
    # Arrange: the placer and the background sync hold separate sessions on one
    # ledger. The sync applies the first lot between the two partial fills.
    engine = make_engine(f"sqlite:///{tmp_path / 'ledger.db'}")
    init_db(engine)
    new_session = session_factory(engine)
    ledger, trade = setup_lot(new_session())
    account = "DU123456"
    intent = prepare_order(ledger, trade, "entry", account=account)
    bind_order(ledger, intent, order_id=100, perm_id=1100, status="Submitted")
    ledger.s.refresh(trade)  # the placer last saw the row WORKING
    order = SimpleNamespace(
        contract=SimpleNamespace(secType="BAG", symbol="SPY"),
        order=SimpleNamespace(
            orderId=100, permId=1100, orderRef=intent.order_ref, account=account
        ),
        orderStatus=OrderStatus(status="Submitted", filled=1),
        fills=[],
        log=[],
    )
    order.fills.append(execution_of(order, 1, "lot-1"))
    reconcile_broker_activity(Ledger(new_session()), [order], [], account=account)
    order.orderStatus = OrderStatus(status="Filled", filled=2)
    order.fills.append(execution_of(order, 1, "lot-2"))
    placer = IBKRPlacer(mock_client, execution_wait=0)

    # Act
    verified = await placer._await_verified_entry(ledger, intent, trade, order, account)

    # Assert
    assert verified
    assert trade.status == TradeStatus.OPEN
    assert trade.contracts == 2


@pytest.mark.parametrize("wait", [float("nan"), float("inf"), -1.0])
def test_placer_rejects_an_unbounded_execution_wait(mock_client, wait):
    with pytest.raises(ValueError):
        IBKRPlacer(mock_client, execution_wait=wait)


async def test_entry_walk_stops_when_the_market_closes(mock_client, monkeypatch):
    # Arrange: the first price is not filled and the market closes mid-walk.
    ledger, trade = setup_lot()
    orders = mock_submissions(mock_client)

    def cancel(order):
        orders[-1].orderStatus.status = "Cancelled"

    mock_client.trading_ib.cancelOrder.side_effect = cancel
    monkeypatch.setattr("tastyagent.ibkr.placer.is_market_open", lambda: False)
    placer = IBKRPlacer(
        mock_client,
        walk_interval=0,
        walk_step=0.10,
        index_call_min_credit_width_ratio=0.201,
    )

    # Act
    result = await Executor(ledger, TradingMode.SANDBOX, placer)._place(trade)

    # Assert
    assert result.action == "error"
    assert len(orders) == 1
    assert trade.status == TradeStatus.CANCELED


def test_placer_rejects_a_walk_interval_beyond_the_cap(mock_client):
    with pytest.raises(ValueError):
        IBKRPlacer(mock_client, walk_interval=900)
