"""--walk mode of scripts/close_recovered_sandbox_positions.py."""

import importlib.util
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "close_recovered_sandbox_positions.py"
)


def _load_script():
    spec = importlib.util.spec_from_file_location("close_recovered", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


crs = _load_script()

# AVGO #522: short 280P / long 270P, short 350C / long 360C (Jan 2027).
LEGS = {748407497: -1, 736400739: 1, 748668705: -1, 748668764: 1}
STRIKES = {
    748407497: ("P", 280.0),
    736400739: ("P", 270.0),
    748668705: ("C", 350.0),
    748668764: ("C", 360.0),
}
BID_ASK = {
    748407497: (9.60, 9.95),
    736400739: (7.35, 7.70),
    748668705: (15.40, 15.75),
    748668764: (12.20, 12.55),
}
FUTURE = datetime.now(UTC) + timedelta(hours=1)
PAST = datetime.now(UTC) - timedelta(seconds=1)
DONE = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}


def make_lot(legs=LEGS, max_debit=6.15):
    return crs.Lot(
        name="AVGO #522 (rem 2)",
        symbol="AVGO",
        contracts=2,
        legs=dict(legs),
        max_debit=max_debit,
        evidence="test",
    )


def make_positions(legs=LEGS):
    return {
        cid: SimpleNamespace(
            position=2 * sign,
            contract=SimpleNamespace(right=STRIKES[cid][0], strike=STRIKES[cid][1]),
        )
        for cid, sign in legs.items()
    }


@pytest.fixture(autouse=True)
def fast_clock(monkeypatch):
    monkeypatch.setattr(crs, "POLL_SECONDS", 0)
    monkeypatch.setattr(crs, "FILL_WAIT_SECONDS", 0)
    monkeypatch.setattr(crs, "CANCEL_WAIT_SECONDS", 0)
    monkeypatch.setattr(crs, "QUOTE_TIMEOUT_SECONDS", 0)


class FakeTrade:
    def __init__(self, status="Submitted", filled=0.0, fills=None):
        self.order = SimpleNamespace(orderRef="TastyAgent_Recovery_t", lmtPrice=5.45)
        self.contract = SimpleNamespace(secType="BAG")
        self.orderStatus = SimpleNamespace(
            status=status, filled=filled, avgFillPrice=0.0
        )
        # Execution counts seen on successive filled() calls; the last one repeats.
        self._fills = list(fills) if fills is not None else [filled]

    def isDone(self):
        return self.orderStatus.status in DONE

    def filled(self):
        return self._fills.pop(0) if len(self._fills) > 1 else self._fills[0]

    def fill(self, qty=2.0):
        self.orderStatus.status = "Filled"
        self.orderStatus.filled = qty
        self._fills = [qty]


class OrderIB:
    """Mimics ib_async: a modification is sent first, then must find a live order."""

    def __init__(self, trade, *, on_modify=None, cancel_works=True, working_at_ib=0):
        self.trade = trade
        self.on_modify = on_modify
        self.cancel_works = cancel_works
        # Number of open-order refreshes in which IB still lists the order as working.
        self.working_at_ib = working_at_ib
        self.sent = []
        self.cancels = 0

    def placeOrder(self, contract, order):
        self.sent.append(order.lmtPrice)
        assert self.trade.orderStatus.status not in DONE
        if self.on_modify:
            self.on_modify(self.trade, order.lmtPrice)
        return self.trade

    def cancelOrder(self, order):
        self.cancels += 1
        if self.cancel_works:
            self.trade.orderStatus.status = "Cancelled"
        return self.trade

    async def reqAllOpenOrdersAsync(self):
        if self.working_at_ib > 0:
            self.working_at_ib -= 1
            self.trade.orderStatus.status = "Submitted"
            return [self.trade]
        return []


class QuoteIB:
    def __init__(self, data_type=1, quotes=BID_ASK):
        self.tickers = {
            cid: SimpleNamespace(bid=bid, ask=ask, marketDataType=data_type)
            for cid, (bid, ask) in quotes.items()
        }
        self.requested_type = None
        self.cancelled = []

    def reqMarketDataType(self, kind):
        self.requested_type = kind

    async def qualifyContractsAsync(self, *contracts):
        return list(contracts)

    def reqMktData(self, contract, *args):
        return self.tickers[contract.conId]

    def cancelMktData(self, contract):
        self.cancelled.append(contract.conId)


def test_combo_debits_of_the_avgo_iron_condor():
    quotes = {cid: crs.Quote(bid, ask) for cid, (bid, ask) in BID_ASK.items()}

    mid, natural = crs.combo_debits(make_lot(), quotes)

    assert mid == pytest.approx(5.45)
    assert natural == pytest.approx(6.15)


def test_walk_prices_climb_one_step_at_a_time_to_the_cap():
    assert crs.walk_prices(5.45, 5.50, 0.01) == [5.45, 5.46, 5.47, 5.48, 5.49, 5.50]
    assert crs.walk_prices(5.454, 5.49, 0.02) == [5.45, 5.47, 5.49]
    assert crs.walk_prices(5.45, 5.50, 0.02) == [5.45, 5.47, 5.49, 5.50]
    assert crs.walk_prices(6.15, 6.15, 0.01) == [6.15]


@pytest.mark.parametrize(
    "start, cap, step",
    [
        (6.20, 6.15, 0.01),
        (0.0, 6.15, 0.01),
        (5.45, 6.15, 0.001),
        (math.nan, 6.15, 0.01),
    ],
)
def test_walk_prices_reject_an_unusable_ladder(start, cap, step):
    with pytest.raises(ValueError):
        crs.walk_prices(start, cap, step)


def test_widest_wing_of_an_iron_condor_is_ten_dollars():
    assert crs.widest_wing(make_lot(), make_positions()) == pytest.approx(10.0)


def test_widest_wing_refuses_an_uncovered_short_leg():
    naked = {748407497: -1, 748668705: -1, 748668764: 1}

    with pytest.raises(ValueError):
        crs.widest_wing(make_lot(legs=naked), make_positions(naked))


def test_close_order_starts_at_the_walk_price():
    contract, order = crs.close_order("DU1", make_lot(), {}, "ref", limit=5.45)

    assert contract.secType == "BAG"
    assert order.action == "BUY"
    assert order.lmtPrice == 5.45
    assert order.totalQuantity == 2


def test_close_order_rejects_a_limit_above_the_cap():
    with pytest.raises(ValueError):
        crs.close_order("DU1", make_lot(max_debit=6.15), {}, "ref", limit=6.16)


async def test_leg_quotes_reads_live_two_sided_quotes():
    ib = QuoteIB()

    quotes = await crs.leg_quotes(ib, list(LEGS))

    assert quotes == {cid: crs.Quote(bid, ask) for cid, (bid, ask) in BID_ASK.items()}
    assert sorted(ib.cancelled) == sorted(LEGS)


async def test_leg_quotes_refuses_delayed_data():
    ib = QuoteIB(data_type=3)

    with pytest.raises(RuntimeError, match="live"):
        await crs.leg_quotes(ib, list(LEGS))
    assert sorted(ib.cancelled) == sorted(LEGS)


async def test_leg_quotes_refuses_a_one_sided_leg():
    one_sided = {**BID_ASK, 736400739: (math.nan, 7.70)}
    ib = QuoteIB(quotes=one_sided)

    with pytest.raises(RuntimeError):
        await crs.leg_quotes(ib, list(LEGS))
    assert sorted(ib.cancelled) == sorted(LEGS)


async def test_walk_reprices_the_same_order_up_to_the_cap():
    trade = FakeTrade()
    ib = OrderIB(trade)

    await crs.walk(ib, trade, [5.45, 5.46, 5.47], 0, FUTURE)

    assert ib.sent == [5.46, 5.47]
    assert trade.order.lmtPrice == 5.47


async def test_walk_stops_once_the_order_fills():
    trade = FakeTrade()
    ib = OrderIB(trade, on_modify=lambda t, price: t.fill() if price >= 5.46 else None)

    await crs.walk(ib, trade, [5.45, 5.46, 5.47, 5.48], 0, FUTURE)

    assert ib.sent == [5.46]


async def test_walk_rechecks_the_order_after_each_wait():
    trade = FakeTrade()
    ib = OrderIB(trade)
    waits = []

    async def fill_during_second_wait(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            trade.fill()

    await crs.walk(
        ib, trade, [5.45, 5.46, 5.47, 5.48], 5, FUTURE, sleep=fill_during_second_wait
    )

    assert ib.sent == [5.46]
    assert waits == [5, 5]


async def test_walk_stops_when_the_plan_expires():
    trade = FakeTrade()
    ib = OrderIB(trade)

    await crs.walk(ib, trade, [5.45, 5.46], 0, PAST)

    assert ib.sent == []


async def test_settle_cancels_an_unfilled_order():
    trade = FakeTrade()
    ib = OrderIB(trade)

    assert await crs.settle(ib, trade, 2) == 0
    assert ib.cancels == 1


async def test_settle_returns_the_fill_once_executions_arrive():
    trade = FakeTrade(status="Filled", filled=2.0, fills=[0.0, 0.0, 2.0])
    ib = OrderIB(trade)

    assert await crs.settle(ib, trade, 2) == 2
    assert ib.cancels == 0


async def test_settle_cancels_an_order_ib_still_works_after_a_local_cancel():
    trade = FakeTrade(status="Cancelled")
    ib = OrderIB(trade, working_at_ib=1)

    assert await crs.settle(ib, trade, 2) == 0
    assert ib.cancels == 1


async def test_settle_raises_while_ib_keeps_the_order_working():
    trade = FakeTrade()
    ib = OrderIB(trade, working_at_ib=99)

    with pytest.raises(RuntimeError, match="still working"):
        await crs.settle(ib, trade, 2)
