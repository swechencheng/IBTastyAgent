"""Book a lot whose options have expired, from the underlying's closing price.

IB reports nothing against an order of ours when options expire: they leave the
account, and a leg that finished in the money leaves shares behind. The exchange
decides the outcome from the closing price alone (an option one cent or more in
the money is exercised), so each strategy on a shared account can book its own
lots without attributing the account's positions.

Assignment before the expiration day is not detected here.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any

from sqlalchemy import select

from ..db.models import ExecutionOrder, Trade, TradeStatus
from ..portfolio.ledger import Ledger
from .reconciliation import pending_order

logger = logging.getLogger(__name__)

SHARES_PER_CONTRACT = 100
# An option at least this far in the money is exercised automatically.
EXERCISE_THRESHOLD = 0.01
# US options stop trading at 16:00 New York time, 21:00 UTC in winter.
SESSION_END_UTC = time(21, 0)

CloseOn = Callable[[str, date], Awaitable[float | None]]


@dataclass(frozen=True)
class ExpiryOutcome:
    """What expiry does to a lot: its cost in dollars and the shares it leaves."""

    exit_debit: float
    shares: int
    exercised: tuple[str, ...]


def _value(field: Any) -> str:
    return str(getattr(field, "value", field)).lower()


def _expiration(leg: Any) -> date:
    day = leg.expiration
    return day if isinstance(day, date) else date.fromisoformat(str(day)[:10])


def expired_on(trade: Any, today: date) -> date | None:
    """The day the lot's last option expired, once that day is over."""
    last = max((_expiration(leg) for leg in trade.legs), default=None)
    return last if last is not None and last < today else None


def settle(legs: Iterable[Any], close: float) -> ExpiryOutcome:
    """Value every leg at the closing price and count the shares exercise delivers."""
    debit = 0.0
    shares = 0
    exercised = []
    for leg in legs:
        is_put = _value(leg.option_type).startswith("p")
        short = "sell" in _value(leg.action)
        strike = float(leg.strike)
        intrinsic = round(strike - close if is_put else close - strike, 6)
        if intrinsic < EXERCISE_THRESHOLD:
            continue
        units = int(leg.quantity)
        value = intrinsic * SHARES_PER_CONTRACT * units
        debit += value if short else -value
        # A put delivers shares to its writer; a call takes them from its writer.
        received = SHARES_PER_CONTRACT * units * (1 if is_put == short else -1)
        shares += received
        exercised.append(
            f"{'short' if short else 'long'} {strike:g}{'P' if is_put else 'C'}"
            f" x{units} {'assigned' if short else 'exercised'}"
            f" ({received:+d} shares at {strike:g})"
        )
    return ExpiryOutcome(round(debit, 2), shares, tuple(exercised))


def _retire_take_profit(ledger: Ledger, trade: Trade) -> None:
    """End the take-profit that died with the options.

    A resting take-profit simply disappears with its contracts, so the cycle may
    never have seen IB end it.
    """
    intents = ledger.s.scalars(
        select(ExecutionOrder).where(
            ExecutionOrder.trade_id == trade.id,
            ExecutionOrder.kind == "tp",
            ExecutionOrder.terminal.is_(False),
        )
    ).all()
    for intent in intents:
        intent.status, intent.terminal = "Expired", True
    trade.tp_order_id = None
    ledger.s.commit()
    acknowledged = [intent.order_id for intent in intents if intent.order_id]
    if acknowledged:
        ledger.record_event(
            trade,
            "order_ended",
            f"Take-profit {', '.join(acknowledged)} retired at expiry; no fill had"
            " been reported for it",
        )


async def settle_expired_lots(
    ledger: Ledger,
    close_on: CloseOn,
    *,
    today: date,
    eligible: Callable[[Trade], bool] | None = None,
) -> list[str]:
    """Close every open lot whose options have all expired; return alerts.

    A lot that cannot be settled is reported and left open, without stopping the
    others or the trading cycle.
    """
    alerts = []
    for trade in ledger.open_trades():
        if trade.status is not TradeStatus.OPEN:
            continue
        if eligible is not None and not eligible(trade):
            continue
        label = f"Trade #{trade.id} ({trade.symbol} {trade.strategy})"
        try:
            alerts.extend(await _settle_lot(ledger, trade, label, close_on, today))
        except Exception as err:  # one lot must not stop the cycle
            ledger.s.rollback()
            logger.exception("Expiry settlement of trade %s failed", trade.id)
            alerts.append(f"⚠️ {label} could not be settled at expiry: {err!r}")
    return alerts


async def _settle_lot(
    ledger: Ledger, trade: Trade, label: str, close_on: CloseOn, today: date
) -> list[str]:
    day = expired_on(trade, today)
    if day is None:
        return []
    if pending_order(ledger, trade.id) is not None:
        return [
            (
                f"⚠️ {label} expired on {day} with an exit order still unresolved;"
                " it is settled once that order is reconciled"
            )
        ]
    close = await close_on(trade.symbol, day)
    if close is None:
        return [
            (
                f"⚠️ {label} expired on {day}; its closing price is not available"
                " yet, so it is not settled"
            )
        ]
    outcome = settle(trade.legs, close)
    _retire_take_profit(ledger, trade)
    result = "; ".join(outcome.exercised) or "worthless"
    ledger.close_trade(
        trade,
        outcome.exit_debit,
        f"Expired {day} at close {close:.2f}: {result}",
        closed_at=datetime.combine(day, SESSION_END_UTC, tzinfo=UTC),
        fees=trade.entry_commission or 0.0,
    )
    if not outcome.shares:
        return []
    detail = (
        f"{outcome.shares:+d} {trade.symbol} shares left in the account by"
        " exercise; this agent does not manage stock"
    )
    ledger.record_event(trade, "assigned", detail)
    return [f"🚨 {label} expired on {day}: {detail}. Close them."]
