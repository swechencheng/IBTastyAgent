"""Operator hold on a lot's take-profit.

A take-profit rests at IB on one side of each of the lot's contracts, and IB allows
one side per option contract in the account. To let another strategy on the shared
account trade the other side, for example to buy back a short that is netted
against our long leg, the take-profit is cancelled for a few minutes and attached
again afterwards.

The hold lives in the lot's event timeline: no schema change, and an audit trail.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from ..db.models import Trade, TradeEvent
from ..portfolio.ledger import Ledger

SUSPENDED = "tp_suspended"
RESUMED = "tp_resumed"
MAX_MINUTES = 120


def suspend(
    ledger: Ledger, trade: Trade, minutes: int, *, now: datetime | None = None
) -> datetime:
    """Keep the lot without a take-profit for ``minutes``; return when the hold ends."""
    if type(minutes) is not int or not 1 <= minutes <= MAX_MINUTES:
        raise ValueError(f"A hold lasts 1 to {MAX_MINUTES} whole minutes")
    until = (now or datetime.now(UTC)) + timedelta(minutes=minutes)
    ledger.record_event(trade, SUSPENDED, f"until {until.isoformat()}")
    return until


def resume(ledger: Ledger, trade: Trade) -> None:
    """End the lot's hold; the next audit attaches its take-profit again."""
    ledger.record_event(trade, RESUMED, "take-profit hold released")


def suspended_until(session, trade_id: int, *, now: datetime | None = None):
    """When the lot's current hold ends, or None if no hold is in force."""
    last = session.scalar(
        select(TradeEvent)
        .where(
            TradeEvent.trade_id == trade_id,
            TradeEvent.kind.in_((SUSPENDED, RESUMED)),
        )
        .order_by(TradeEvent.id.desc())
        .limit(1)
    )
    if last is None or last.kind != SUSPENDED:
        return None
    until = datetime.fromisoformat(last.detail.removeprefix("until "))
    return until if until > (now or datetime.now(UTC)) else None
