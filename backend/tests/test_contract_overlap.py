"""One option contract, one direction: lots must not hold a contract both ways."""

from datetime import date
from types import SimpleNamespace

from tastyagent.db.models import TradeStatus
from tastyagent.models import Action, Leg, OptionType
from tastyagent.risk.contract_overlap import overlap_violation

JAN = date(2027, 1, 15)
SELL, BUY = "sell_to_open", "buy_to_open"


def leg(right, strike, action, quantity=1, expiration=JAN):
    return SimpleNamespace(
        option_type=right,
        strike=strike,
        expiration=expiration,
        action=action,
        quantity=quantity,
    )


def lot(lot_id, symbol, *legs, status=TradeStatus.OPEN):
    return SimpleNamespace(id=lot_id, symbol=symbol, legs=list(legs), status=status)


def held(symbol, right, strike, quantity, expiry="20270115"):
    """A net position of the whole account, as IB reports it."""
    contract = SimpleNamespace(
        secType="OPT",
        symbol=symbol,
        lastTradeDateOrContractMonth=expiry,
        right=right,
        strike=strike,
    )
    return SimpleNamespace(contract=contract, position=quantity)


# Lot 56 is short the 135 put and long the 130 put.
LOT_56 = lot(56, "NVDA", leg("put", 135, SELL), leg("put", 130, BUY))


def test_a_lot_long_what_another_lot_is_short_is_refused():
    condor_puts = [leg("put", 145, SELL), leg("put", 135, BUY)]
    reason = overlap_violation("NVDA", condor_puts, [LOT_56])
    assert "#56" in reason and "135" in reason


def test_lots_may_share_a_contract_in_the_same_direction():
    wider = [leg("put", 135, SELL), leg("put", 125, BUY)]
    assert overlap_violation("NVDA", wider, [LOT_56]) is None


def test_other_underlyings_rights_and_expiries_do_not_collide():
    assert overlap_violation("AMD", [leg("put", 135, BUY)], [LOT_56]) is None
    assert overlap_violation("NVDA", [leg("call", 135, BUY)], [LOT_56]) is None
    february = [leg("put", 135, BUY, expiration=date(2027, 2, 19))]
    assert overlap_violation("NVDA", february, [LOT_56]) is None


def test_candidate_legs_with_enum_fields_are_compared_alike():
    candidate = [Leg(OptionType.PUT, 135.0, JAN, Action.BUY_TO_OPEN)]
    assert "#56" in overlap_violation("NVDA", candidate, [LOT_56])


def test_the_lot_under_review_is_not_its_own_conflict():
    reversed_legs = [leg("put", 135, BUY), leg("put", 130, SELL)]
    assert overlap_violation("NVDA", reversed_legs, [LOT_56], own_id=56) is None


def test_an_unfilled_working_lot_blocks_the_other_direction():
    working = lot(57, "NVDA", leg("put", 140, BUY), status=TradeStatus.WORKING)
    assert "#57" in overlap_violation("NVDA", [leg("put", 140, SELL)], [working])


def test_a_contract_another_strategy_holds_the_other_way_is_refused():
    account = [held("NVDA", "P", 130.0, -1)]
    reason = overlap_violation("NVDA", [leg("put", 130, BUY)], [], positions=account)
    assert "another strategy" in reason and "130" in reason


def test_a_netted_foreign_position_is_found_behind_an_own_lot():
    # The account shows no 130 put: lot 56 is long one, another strategy short one.
    account = [held("NVDA", "P", 135.0, -1)]
    more_of_the_same = [leg("put", 135, SELL), leg("put", 130, BUY)]
    reason = overlap_violation("NVDA", more_of_the_same, [LOT_56], positions=account)
    assert "another strategy" in reason and "130" in reason


def test_own_holdings_are_not_mistaken_for_another_strategy():
    account = [held("NVDA", "P", 135.0, -1), held("NVDA", "P", 130.0, 1)]
    more_of_the_same = [leg("put", 135, SELL), leg("put", 130, BUY)]
    assert (
        overlap_violation("NVDA", more_of_the_same, [LOT_56], positions=account) is None
    )


def test_a_foreign_holding_in_the_same_direction_is_allowed():
    account = [held("NVDA", "P", 120.0, -2)]
    assert (
        overlap_violation("NVDA", [leg("put", 120, SELL)], [], positions=account)
        is None
    )


def test_an_unfilled_working_lot_is_not_counted_as_a_holding():
    working = lot(57, "NVDA", leg("put", 140, BUY), status=TradeStatus.WORKING)
    assert (
        overlap_violation("NVDA", [leg("put", 140, BUY)], [working], positions=[])
        is None
    )


def test_whole_lot_quantities_are_netted_against_the_account():
    ten_lot = lot(15, "IBIT", leg("put", 31, SELL, 10), leg("put", 30, BUY, 10))
    account = [held("IBIT", "P", 31.0, -10), held("IBIT", "P", 30.0, 10)]
    again = [leg("put", 31, SELL, 10), leg("put", 30, BUY, 10)]
    assert overlap_violation("IBIT", again, [ten_lot], positions=account) is None


def test_stock_positions_of_the_same_symbol_are_ignored():
    shares = SimpleNamespace(
        contract=SimpleNamespace(secType="STK", symbol="NVDA"), position=-100
    )
    assert (
        overlap_violation("NVDA", [leg("put", 130, BUY)], [], positions=[shares])
        is None
    )


def test_a_leg_the_reviewed_lot_already_holds_is_not_checked_against_the_account():
    # A roll keeps its 135/130 puts. The account snapshot shows neither of them
    # (netted away or not yet synchronised): nothing new is opened on them.
    kept = [leg("put", 135, SELL), leg("put", 130, BUY)]
    assert overlap_violation("NVDA", kept, [LOT_56], own_id=56, positions=[]) is None


def test_a_new_leg_of_a_roll_is_still_checked_against_the_account():
    account = [held("NVDA", "P", 135.0, -1), held("NVDA", "P", 125.0, -1)]
    rolled_down = [leg("put", 135, SELL), leg("put", 125, BUY)]
    reason = overlap_violation(
        "NVDA", rolled_down, [LOT_56], own_id=56, positions=account
    )
    assert "another strategy" in reason and "125" in reason


def test_an_unfilled_entry_holds_nothing_and_is_checked_against_the_account():
    entering = lot(58, "NVDA", leg("put", 130, BUY), status=TradeStatus.WORKING)
    account = [held("NVDA", "P", 130.0, -1)]
    reason = overlap_violation(
        "NVDA", entering.legs, [entering], own_id=58, positions=account
    )
    assert "another strategy" in reason


def test_a_roll_is_not_refused_for_a_leg_it_keeps():
    # Lot 9 is long the 135 put that lot 56 is short. Rolling its call side keeps
    # the put wing: nothing is opened on the 135 put.
    condor = lot(
        9,
        "NVDA",
        leg("put", 145, SELL),
        leg("put", 135, BUY),
        leg("call", 160, SELL),
        leg("call", 165, BUY),
    )
    rolled_calls = [
        leg("put", 145, SELL),
        leg("put", 135, BUY),
        leg("call", 165, SELL),
        leg("call", 170, BUY),
    ]
    assert overlap_violation("NVDA", rolled_calls, [condor, LOT_56], own_id=9) is None


def test_an_account_snapshot_showing_none_of_our_contracts_is_not_trusted():
    # An empty or lagging snapshot would make our own short look like someone
    # else's long.
    more_of_the_same = [leg("put", 135, SELL), leg("put", 130, BUY)]
    assert overlap_violation("NVDA", more_of_the_same, [LOT_56], positions=[]) is None
    elsewhere = [held("AMD", "P", 100.0, -1)]
    assert (
        overlap_violation("NVDA", more_of_the_same, [LOT_56], positions=elsewhere)
        is None
    )
