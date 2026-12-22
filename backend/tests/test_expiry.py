"""Booking a lot whose options have expired, from the underlying's closing price."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from tastyagent.config import TradingMode
from tastyagent.db.models import TradeEvent, TradeStatus
from tastyagent.db.session import in_memory_session
from tastyagent.execution.expiry import expired_on, settle, settle_expired_lots
from tastyagent.execution.reconciliation import bind_order, prepare_order
from tastyagent.ibkr.marketdata import get_underlying_close
from tastyagent.models import Action, Leg, OptionType, Strategy
from tastyagent.portfolio.ledger import Ledger

from .conftest import make_candidate

FRIDAY = date(2026, 12, 18)
MONDAY = date(2026, 12, 21)
SELL, BUY = "sell_to_open", "buy_to_open"


def leg(right, strike, action, quantity=1, expiration=FRIDAY):
    return SimpleNamespace(
        option_type=right,
        strike=strike,
        expiration=expiration,
        action=action,
        quantity=quantity,
    )


PUT_SPREAD = [leg("put", 135, SELL), leg("put", 130, BUY)]


def test_options_out_of_the_money_expire_worthless():
    outcome = settle(PUT_SPREAD, close=141.0)
    assert (outcome.exit_debit, outcome.shares, outcome.exercised) == (0.0, 0, ())


def test_a_spread_wholly_in_the_money_costs_its_width_and_leaves_no_shares():
    outcome = settle(PUT_SPREAD, close=125.0)
    assert outcome.exit_debit == 500.0
    assert outcome.shares == 0
    assert len(outcome.exercised) == 2


def test_a_short_put_in_the_money_alone_is_assigned_shares():
    outcome = settle(PUT_SPREAD, close=132.0)
    assert outcome.exit_debit == 300.0
    assert outcome.shares == 100
    (assigned,) = outcome.exercised
    assert "135" in assigned and "assigned" in assigned


def test_a_short_call_in_the_money_alone_is_assigned_short_shares():
    condor_calls = [leg("call", 160, SELL), leg("call", 165, BUY)]
    outcome = settle(condor_calls, close=162.0)
    assert (outcome.exit_debit, outcome.shares) == (200.0, -100)


def test_a_long_option_in_the_money_alone_is_exercised_for_a_credit():
    outcome = settle([leg("call", 160, BUY)], close=163.5)
    assert (outcome.exit_debit, outcome.shares) == (-350.0, 100)


def test_every_contract_of_the_lot_is_settled():
    naked = [leg("put", 64, SELL, quantity=2)]
    outcome = settle(naked, close=60.5)
    assert (outcome.exit_debit, outcome.shares) == (700.0, 200)


@pytest.mark.parametrize(
    "close,shares", [(135.0, 0), (134.995, 0), (134.99, 100), (134.0, 100)]
)
def test_an_option_is_exercised_from_one_cent_in_the_money(close, shares):
    assert settle([leg("put", 135, SELL)], close=close).shares == shares


def test_candidate_legs_with_enum_fields_settle_alike():
    legs = [Leg(OptionType.PUT, 135.0, FRIDAY, Action.SELL_TO_OPEN)]
    assert settle(legs, close=132.0).shares == 100


def test_a_lot_has_expired_once_the_day_after_its_last_expiration_begins():
    lot = SimpleNamespace(legs=PUT_SPREAD)
    assert expired_on(lot, today=MONDAY) == FRIDAY
    assert expired_on(lot, today=date(2026, 12, 19)) == FRIDAY
    assert expired_on(lot, today=FRIDAY) is None
    later_leg = [*PUT_SPREAD, leg("put", 120, BUY, expiration=date(2027, 1, 15))]
    assert expired_on(SimpleNamespace(legs=later_leg), today=MONDAY) is None


def open_put_spread(ledger, expiration=FRIDAY):
    candidate = make_candidate(
        symbol="NVDA",
        strategy=Strategy.PUT_CREDIT_SPREAD,
        legs=(
            Leg(OptionType.PUT, 135.0, expiration, Action.SELL_TO_OPEN),
            Leg(OptionType.PUT, 130.0, expiration, Action.BUY_TO_OPEN),
        ),
        net_credit=120.0,
        max_profit=120.0,
        max_loss=380.0,
        buying_power_reduction=380.0,
    )
    lot = ledger.record_planned(candidate, 1, "held", TradingMode.SANDBOX)
    lot.execution_verified = True
    ledger.mark_open(lot)
    return lot


def closes(prices):
    async def close_on(symbol, day):
        return prices.get((symbol, day))

    return close_on


async def test_an_expired_lot_out_of_the_money_is_closed_at_full_profit():
    ledger = Ledger(in_memory_session())
    lot = open_put_spread(ledger)

    alerts = await settle_expired_lots(
        ledger, closes({("NVDA", FRIDAY): 141.0}), today=MONDAY
    )

    assert alerts == []
    assert lot.status is TradeStatus.CLOSED
    assert lot.realized_pnl == lot.entry_credit
    assert "Expired 2026-12-18" in lot.exit_reason and "141.00" in lot.exit_reason


async def test_an_assigned_lot_is_closed_at_intrinsic_value_and_raises_an_alert():
    ledger = Ledger(in_memory_session())
    lot = open_put_spread(ledger)

    (alert,) = await settle_expired_lots(
        ledger, closes({("NVDA", FRIDAY): 132.0}), today=MONDAY
    )

    assert lot.status is TradeStatus.CLOSED
    assert lot.realized_pnl == lot.entry_credit - 300.0
    assert f"#{lot.id}" in alert and "+100 NVDA" in alert
    assigned = ledger.s.scalars(
        select(TradeEvent).where(TradeEvent.kind == "assigned")
    ).one()
    assert "+100 NVDA" in assigned.detail


async def test_a_lot_is_left_open_until_its_closing_price_is_known():
    ledger = Ledger(in_memory_session())
    lot = open_put_spread(ledger)

    (alert,) = await settle_expired_lots(ledger, closes({}), today=MONDAY)

    assert lot.status is TradeStatus.OPEN
    assert f"#{lot.id}" in alert and "closing price" in alert


async def test_lots_still_alive_are_not_touched():
    ledger = Ledger(in_memory_session())
    lot = open_put_spread(ledger, expiration=date(2027, 1, 15))

    assert await settle_expired_lots(ledger, closes({}), today=MONDAY) == []
    assert lot.status is TradeStatus.OPEN


async def test_settling_retires_the_take_profit_that_died_with_the_options():
    ledger = Ledger(in_memory_session())
    lot = open_put_spread(ledger)
    intent = prepare_order(ledger, lot, "tp", account="paper")
    bind_order(ledger, intent, order_id=2781, status="Submitted")
    lot.tp_order_id = "2781"
    ledger.s.commit()

    alerts = await settle_expired_lots(
        ledger, closes({("NVDA", FRIDAY): 141.0}), today=MONDAY
    )

    assert alerts == []  # a resting take-profit dying at expiry is the normal case
    assert lot.tp_order_id is None
    assert intent.terminal and intent.status == "Expired"
    retired = ledger.s.scalars(
        select(TradeEvent).where(TradeEvent.kind == "order_ended")
    ).one()
    assert "2781" in retired.detail


async def test_a_lot_with_an_exit_still_unresolved_waits_for_reconciliation():
    ledger = Ledger(in_memory_session())
    lot = open_put_spread(ledger)
    prepare_order(ledger, lot, "close", account="paper", reason="Defensive close")

    (alert,) = await settle_expired_lots(
        ledger, closes({("NVDA", FRIDAY): 141.0}), today=MONDAY
    )

    assert lot.status is TradeStatus.OPEN
    assert f"#{lot.id}" in alert and "unresolved" in alert


async def test_lots_the_cycle_may_not_manage_are_skipped():
    ledger = Ledger(in_memory_session())
    lot = open_put_spread(ledger)

    alerts = await settle_expired_lots(
        ledger,
        closes({("NVDA", FRIDAY): 141.0}),
        today=MONDAY,
        eligible=lambda trade: False,
    )

    assert alerts == [] and lot.status is TradeStatus.OPEN


async def test_the_entry_commission_comes_off_the_result_of_an_expired_lot():
    ledger = Ledger(in_memory_session())
    lot = open_put_spread(ledger)
    lot.entry_commission = 2.60
    ledger.s.commit()

    await settle_expired_lots(ledger, closes({("NVDA", FRIDAY): 141.0}), today=MONDAY)

    assert lot.realized_pnl == pytest.approx(lot.entry_credit - 2.60)


async def test_one_lot_that_cannot_be_settled_does_not_stop_the_others():
    ledger = Ledger(in_memory_session())
    broken, healthy = open_put_spread(ledger), open_put_spread(ledger)

    async def close_on(symbol, day):
        if not close_on.failed:
            close_on.failed = True
            raise RuntimeError("history farm offline")
        return 141.0

    close_on.failed = False

    (alert,) = await settle_expired_lots(ledger, close_on, today=MONDAY)

    assert f"#{broken.id}" in alert and "history farm offline" in alert
    assert broken.status is TradeStatus.OPEN
    assert healthy.status is TradeStatus.CLOSED


def test_a_lot_without_legs_has_not_expired():
    assert expired_on(SimpleNamespace(legs=[]), today=MONDAY) is None


def daily_bars(*closes_by_day):
    ib = MagicMock()
    ib.qualifyContractsAsync = AsyncMock(return_value=[])
    ib.reqHistoricalDataAsync = AsyncMock(
        return_value=[SimpleNamespace(date=day, close=px) for day, px in closes_by_day]
    )
    return ib


async def test_the_closing_price_is_read_from_the_daily_bar_of_that_day():
    ib = daily_bars((date(2026, 12, 17), 140.10), (FRIDAY, 141.24), (MONDAY, 139.00))
    assert await get_underlying_close(ib, "NVDA", FRIDAY, today=MONDAY) == 141.24


async def test_the_closing_price_is_unknown_without_a_bar_for_that_day():
    ib = daily_bars((date(2026, 12, 17), 140.10), (MONDAY, 139.00))
    assert await get_underlying_close(ib, "NVDA", FRIDAY, today=MONDAY) is None


async def test_the_closing_price_is_unknown_when_ib_does_not_answer():
    ib = daily_bars()
    ib.reqHistoricalDataAsync.side_effect = TimeoutError
    assert await get_underlying_close(ib, "NVDA", FRIDAY, today=MONDAY) is None


async def test_enough_history_is_requested_to_reach_the_expiration_day():
    ib = daily_bars((FRIDAY, 141.24))
    await get_underlying_close(ib, "NVDA", FRIDAY, today=date(2027, 1, 20))
    assert ib.reqHistoricalDataAsync.call_args.kwargs["durationStr"] == "36 D"
