"""Which way an order trades each option contract, and which working orders oppose it."""

import pytest
from ib_async import ComboLeg, Contract, LimitOrder, Option, OrderStatus, Stock, Trade

from tastyagent.ibkr.order_sides import leg_sides, opposing_orders


def bag(symbol, *legs):
    return Contract(
        secType="BAG",
        symbol=symbol,
        comboLegs=[ComboLeg(conId=cid, ratio=1, action=act) for cid, act in legs],
    )


def working(contract, action, account="paper", order_id=1):
    order = LimitOrder(action, 1, 1.0, orderId=order_id, account=account)
    return Trade(contract, order, OrderStatus(status="Submitted"))


# Lot A is short the 135 put and long the 130 put; its exit buys the 135 back.
EXIT_OF_A = bag("NVDA", (130, "BUY"), (135, "SELL"))
# Lot B is long the 135 put and short the 145 put; its exit sells the 135.
EXIT_OF_B = bag("NVDA", (135, "BUY"), (145, "SELL"))


def test_bag_legs_follow_the_direction_of_the_parent_order():
    assert leg_sides(EXIT_OF_A, "BUY") == {130: True, 135: False}
    assert leg_sides(EXIT_OF_A, "SELL") == {130: False, 135: True}


def test_a_single_option_trades_the_way_of_its_order():
    assert leg_sides(Option(conId=7), "BUY") == {7: True}
    assert leg_sides(Option(conId=7), "SELL") == {7: False}


def test_an_unknown_direction_is_refused():
    with pytest.raises(ValueError, match="direction"):
        leg_sides(Option(conId=7), "SSHORT")


def test_the_order_on_the_other_side_of_a_shared_contract_is_reported():
    exit_a = working(EXIT_OF_A, "SELL", order_id=2781)
    assert opposing_orders([exit_a], leg_sides(EXIT_OF_B, "SELL"), "paper") == [exit_a]


def test_a_single_leg_order_on_the_other_side_is_reported():
    cover = working(Option(conId=130), "BUY", order_id=9)
    assert opposing_orders([cover], leg_sides(EXIT_OF_A, "SELL"), "paper") == [cover]


def test_orders_on_the_same_side_or_on_other_contracts_do_not_oppose():
    same_side = working(Option(conId=135), "BUY")
    elsewhere = working(bag("NVDA", (150, "BUY"), (160, "SELL")), "SELL")
    wish = leg_sides(EXIT_OF_A, "SELL")
    assert opposing_orders([same_side, elsewhere], wish, "paper") == []


def test_orders_of_another_account_are_ignored():
    other = working(Option(conId=135), "SELL", account="someone-else")
    assert opposing_orders([other], leg_sides(EXIT_OF_A, "SELL"), "paper") == []


def test_stock_orders_are_ignored():
    shares = working(Stock("NVDA", "SMART", "USD", conId=135), "SELL")
    assert opposing_orders([shares], leg_sides(EXIT_OF_A, "SELL"), "paper") == []


def test_orders_ib_cannot_describe_are_left_for_ib_to_judge():
    no_legs = working(Contract(secType="BAG", symbol="NVDA"), "BUY")
    odd_side = working(Option(conId=135), "SSHORT")
    wish = leg_sides(EXIT_OF_A, "SELL")
    assert opposing_orders([no_legs, odd_side], wish, "paper") == []
