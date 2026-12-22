"""Operator hold on a lot's take-profit, kept in the lot's event timeline."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from tastyagent.config import TradingMode
from tastyagent.db.models import TradeEvent
from tastyagent.db.session import in_memory_session
from tastyagent.execution.tp_suspension import (
    MAX_MINUTES,
    resume,
    suspend,
    suspended_until,
)
from tastyagent.portfolio.ledger import Ledger

from .conftest import make_candidate

NOON = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def minutes(count):
    return timedelta(minutes=count)


def open_lot(ledger=None):
    ledger = ledger or Ledger(in_memory_session())
    trade = ledger.record_planned(make_candidate(), 1, "test", TradingMode.SANDBOX)
    trade.execution_verified = True
    ledger.mark_open(trade)
    return ledger, trade


def test_a_lot_without_a_hold_is_not_suspended():
    ledger, trade = open_lot()
    assert suspended_until(ledger.s, trade.id, now=NOON) is None


def test_a_hold_lasts_for_the_requested_minutes():
    ledger, trade = open_lot()

    until = suspend(ledger, trade, 15, now=NOON)

    assert until == NOON + minutes(15)
    assert suspended_until(ledger.s, trade.id, now=NOON + minutes(14)) == until
    assert suspended_until(ledger.s, trade.id, now=NOON + minutes(15)) is None


def test_resuming_ends_the_hold_early():
    ledger, trade = open_lot()
    suspend(ledger, trade, 15, now=NOON)

    resume(ledger, trade)

    assert suspended_until(ledger.s, trade.id, now=NOON + minutes(1)) is None


def test_a_new_hold_replaces_an_earlier_one():
    ledger, trade = open_lot()
    suspend(ledger, trade, 60, now=NOON)

    until = suspend(ledger, trade, 5, now=NOON + minutes(1))

    assert until == NOON + minutes(6)
    assert suspended_until(ledger.s, trade.id, now=NOON + minutes(7)) is None


def test_a_hold_applies_to_its_own_lot_only():
    ledger, held = open_lot()
    _, other = open_lot(ledger)
    suspend(ledger, held, 15, now=NOON)

    assert suspended_until(ledger.s, other.id, now=NOON + minutes(1)) is None


@pytest.mark.parametrize("duration", [0, -5, MAX_MINUTES + 1, 2.5, True])
def test_the_duration_must_be_whole_minutes_within_the_limit(duration):
    ledger, trade = open_lot()
    with pytest.raises(ValueError, match="minutes"):
        suspend(ledger, trade, duration, now=NOON)


def test_hold_and_release_are_written_to_the_lots_timeline():
    ledger, trade = open_lot()
    suspend(ledger, trade, 15, now=NOON)
    resume(ledger, trade)

    kinds = [
        e.kind
        for e in ledger.s.scalars(
            select(TradeEvent)
            .where(TradeEvent.kind.like("tp_%"))
            .order_by(TradeEvent.id)
        )
    ]
    assert kinds == ["tp_suspended", "tp_resumed"]
