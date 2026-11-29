"""ib_async protocol patches, exercised against ib_async's real Wrapper.

ib_async 2.1.0 treats any code outside its short warning list that arrives on an
order's id as a rejection and marks the trade Cancelled. For the codes below IB is
still working the order:

- 10349 "Order TIF was set to DAY based on order preset": an informational notice;
- 10148 "... cannot be cancelled, state: PendingCancel" and 161 "Cancel attempted
  when order is not in a cancellable state": IB refused a cancel request.

Sandbox gateway log: order 619 (an NFLX combo) got Error 161 and ib_async logged
"Canceled order"; a later cancel got 161 again, and IB's own "Error 202 ... Order
Canceled" came after that, so the order had been working the whole time.
xiaoxiao_opt_strat placed its next walk order on such a false Cancelled
(2026-11-24) and both orders filled.
"""

from ib_async import IB, Contract, ContractDetails, Order, OrderStatus, Trade

import tastyagent.ibkr  # noqa: F401  (importing the package applies the patches)


def _working_trade(ib, order_id=7, status="Submitted"):
    order = Order(orderId=order_id, action="BUY", totalQuantity=1)
    trade = Trade(
        contract=Contract(),
        order=order,
        orderStatus=OrderStatus(orderId=order_id, status=status),
        fills=[],
        log=[],
    )
    ib.wrapper.trades[(ib.wrapper.clientId, order_id)] = trade
    return trade


def test_tif_preset_notice_does_not_cancel_a_working_order():
    ib = IB()
    trade = _working_trade(ib)

    ib.wrapper.error(7, 10349, "Order TIF was set to DAY based on order preset.", "")

    assert trade.orderStatus.status == "Submitted"
    assert trade.log[-1].errorCode == 10349


def test_a_real_rejection_still_cancels_the_order():
    ib = IB()
    trade = _working_trade(ib)

    ib.wrapper.error(
        7, 201, "Order rejected - reason:Cannot have open orders on both sides", ""
    )

    assert trade.orderStatus.status == "Cancelled"


def test_refused_cancel_of_a_pending_cancel_order_keeps_it_live():
    ib = IB()
    trade = _working_trade(ib, 24, "PendingCancel")

    ib.wrapper.error(
        24,
        10148,
        "OrderId 24 that needs to be cancelled cannot be cancelled, state: PendingCancel.",
        "",
    )

    assert trade.orderStatus.status == "PendingCancel"
    assert not trade.isDone()
    assert trade.log[-1].errorCode == 10148


def test_refused_cancel_of_a_filled_order_does_not_mark_it_cancelled():
    ib = IB()
    trade = _working_trade(ib, 24, "PendingCancel")

    ib.wrapper.error(
        24,
        10148,
        "OrderId 24 that needs to be cancelled cannot be cancelled, state: Filled.",
        "",
    )

    # IB reports the fill itself through orderStatus and execDetails.
    assert trade.orderStatus.status == "PendingCancel"


def test_cancel_reject_confirming_the_order_is_cancelled_still_ends_the_trade():
    ib = IB()
    trade = _working_trade(ib, 24, "PendingCancel")

    ib.wrapper.error(
        24,
        10148,
        "OrderId 24 that needs to be cancelled cannot be cancelled, state: Cancelled.",
        "",
    )

    assert trade.orderStatus.status == "Cancelled"


def test_not_cancellable_notice_keeps_the_order_status():
    ib = IB()
    trade = _working_trade(ib, 619, "Submitted")

    ib.wrapper.error(
        619,
        161,
        "Cancel attempted when order is not in a cancellable state.  Order permId =1458672779",
        "",
    )

    assert trade.orderStatus.status == "Submitted"
    assert trade in ib.openTrades()


def test_kept_messages_still_reach_error_listeners():
    ib = IB()
    _working_trade(ib)
    seen = []
    ib.errorEvent += lambda req_id, code, text, contract: seen.append((req_id, code))

    ib.wrapper.error(7, 10349, "Order TIF was set to DAY based on order preset.", "")

    assert seen == [(7, 10349)]


def test_socket_messages_reach_the_patched_handler():
    ib = IB()
    trade = _working_trade(ib, 24, "PendingCancel")
    decoder = ib.client.decoder  # what the socket reader feeds
    decoder.serverVersion = 176  # connected sessions append advancedOrderRejectJson

    refusal = (
        "OrderId 24 that needs to be cancelled cannot be cancelled, "
        "state: PendingCancel."
    )

    decoder.interpret(["4", "2", "24", "10148", refusal, ""])  # msgId 4: error

    assert trade.orderStatus.status == "PendingCancel"
    assert trade.log[-1].errorCode == 10148


def test_late_contract_details_packet_is_ignored():
    ib = IB()

    ib.wrapper.contractDetails(4242, ContractDetails())  # request 4242 already ended

    assert 4242 not in ib.wrapper._results


def test_patches_install_once():
    from ib_async.wrapper import Wrapper

    from tastyagent.ibkr.ib_patches import apply_ib_async_patches

    installed = (Wrapper.error, Wrapper.contractDetails)
    apply_ib_async_patches()

    assert (Wrapper.error, Wrapper.contractDetails) == installed
