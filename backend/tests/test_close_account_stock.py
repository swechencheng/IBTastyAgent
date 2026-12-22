"""scripts/close_account_stock_positions.py: closing assigned stock in the paper account."""

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SCRIPT = SCRIPTS / "close_account_stock_positions.py"


def _load_script():
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("close_account_stock", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(SCRIPTS))
    return module


cas = _load_script()

ACCOUNT = "DU0000001"
LONG_ID = 4815747
SHORT_ID = 882732191
DONE = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}


def long_lot(**changes):
    fields = {
        "name": "NVDA assigned",
        "symbol": "NVDA",
        "con_id": LONG_ID,
        "shares": 500,
        "worst_price": 139.80,
        "evidence": "test",
    }
    return cas.StockLot(**{**fields, **changes})


def short_lot(**changes):
    fields = {
        "name": "CBRS assigned short",
        "symbol": "CBRS",
        "con_id": SHORT_ID,
        "shares": -100,
        "worst_price": 139.50,
        "evidence": "test",
    }
    return cas.StockLot(**{**fields, **changes})


def stock_position(lot, **changes):
    contract = {
        "conId": lot.con_id,
        "secType": "STK",
        "symbol": lot.symbol,
        "currency": "USD",
        "primaryExchange": "NASDAQ",
    }
    quantity = changes.pop("position", lot.shares)
    return SimpleNamespace(
        account=ACCOUNT,
        position=quantity,
        contract=SimpleNamespace(**{**contract, **changes}),
    )


def write_plan(tmp_path, rows, valid_until="2099-01-01T20:45:00+00:00"):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"valid_until": valid_until, "positions": rows}))
    return path


def plan_row(lot):
    return {
        "name": lot.name,
        "symbol": lot.symbol,
        "con_id": lot.con_id,
        "shares": lot.shares,
        "worst_price": lot.worst_price,
        "evidence": lot.evidence,
    }


@pytest.fixture(autouse=True)
def fast_clock(monkeypatch):
    monkeypatch.setattr(cas.recovered, "POLL_SECONDS", 0)
    monkeypatch.setattr(cas.recovered, "FILL_WAIT_SECONDS", 0)
    monkeypatch.setattr(cas.recovered, "CANCEL_WAIT_SECONDS", 0)
    monkeypatch.setattr(cas.recovered, "EXECUTION_WAIT_SECONDS", 0)
    monkeypatch.setattr(cas, "QUOTE_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(cas, "POLL_SECONDS", 0)


def test_load_plan_reads_long_and_short_positions(tmp_path):
    path = write_plan(tmp_path, [plan_row(long_lot()), plan_row(short_lot())])

    lots, valid_until = cas.load_plan(path)

    assert lots == [long_lot(), short_lot()]
    assert valid_until == datetime(2099, 1, 1, 20, 45, tzinfo=UTC)


@pytest.mark.parametrize(
    "changes",
    [
        {"shares": 0},
        {"shares": 100.0},
        {"worst_price": 0},
        {"worst_price": float("inf")},
        {"evidence": ""},
        {"con_id": "4815747"},
    ],
)
def test_load_plan_rejects_an_unusable_position(tmp_path, changes):
    path = write_plan(tmp_path, [{**plan_row(long_lot()), **changes}])

    with pytest.raises(ValueError):
        cas.load_plan(path)


def test_load_plan_rejects_the_same_stock_twice(tmp_path):
    path = write_plan(
        tmp_path, [plan_row(long_lot()), plan_row(long_lot(name="NVDA again"))]
    )

    with pytest.raises(ValueError, match="once"):
        cas.load_plan(path)


def test_load_plan_requires_a_timezone_aware_expiry(tmp_path):
    path = write_plan(
        tmp_path, [plan_row(long_lot())], valid_until="2099-01-01T20:45:00"
    )

    with pytest.raises(ValueError, match="timezone"):
        cas.load_plan(path)


def test_a_long_position_is_sold_and_a_short_one_is_bought_back():
    assert cas.closing_action(long_lot()) == "SELL"
    assert cas.closing_action(short_lot()) == "BUY"


def test_check_position_accepts_the_planned_quantity():
    lot = long_lot()

    cas.check_position(lot, {LONG_ID: stock_position(lot)})


@pytest.mark.parametrize(
    "changes",
    [
        {"position": 400},
        {"position": -500},
        {"secType": "OPT"},
        {"symbol": "NVD"},
        {"currency": "EUR"},
    ],
)
def test_check_position_rejects_a_position_that_differs_from_the_plan(changes):
    lot = long_lot()

    with pytest.raises(ValueError):
        cas.check_position(lot, {LONG_ID: stock_position(lot, **changes)})


def test_check_position_rejects_a_missing_position():
    with pytest.raises(ValueError):
        cas.check_position(long_lot(), {})


def working_order(con_id, sec_type="STK", account=ACCOUNT, status="Submitted"):
    return SimpleNamespace(
        order=SimpleNamespace(account=account),
        contract=SimpleNamespace(conId=con_id, secType=sec_type, comboLegs=[]),
        isDone=lambda: status in DONE,
    )


def test_a_working_order_on_the_same_stock_blocks_the_close():
    with pytest.raises(ValueError, match="working order"):
        cas.check_no_working_orders([long_lot()], [working_order(LONG_ID)], ACCOUNT)


def test_other_working_orders_do_not_block_the_close():
    orders = [
        working_order(SHORT_ID),
        working_order(LONG_ID, account="DU9999999"),
        working_order(LONG_ID, status="Cancelled"),
    ]

    cas.check_no_working_orders([long_lot()], orders, ACCOUNT)


def test_a_sale_is_priced_just_below_the_bid():
    limit = cas.limit_price(long_lot(), cas.recovered.Quote(bid=141.23, ask=141.24))

    assert limit == pytest.approx(140.80)


def test_a_sale_is_never_priced_below_the_worst_price():
    lot = long_lot(worst_price=141.00)

    limit = cas.limit_price(lot, cas.recovered.Quote(bid=141.23, ask=141.24))

    assert limit == pytest.approx(141.00)


def test_a_purchase_is_priced_just_above_the_ask():
    limit = cas.limit_price(short_lot(), cas.recovered.Quote(bid=137.99, ask=138.11))

    assert limit == pytest.approx(138.53)


def test_a_purchase_is_never_priced_above_the_worst_price():
    lot = short_lot(worst_price=138.20)

    limit = cas.limit_price(lot, cas.recovered.Quote(bid=137.99, ask=138.11))

    assert limit == pytest.approx(138.20)


def test_a_sale_is_refused_once_the_bid_is_below_the_worst_price():
    with pytest.raises(ValueError, match="worst price"):
        cas.limit_price(long_lot(), cas.recovered.Quote(bid=139.79, ask=139.81))


def test_a_purchase_is_refused_once_the_ask_is_above_the_worst_price():
    with pytest.raises(ValueError, match="worst price"):
        cas.limit_price(short_lot(), cas.recovered.Quote(bid=139.40, ask=139.51))


def test_close_order_is_a_day_limit_on_smart_for_the_whole_position():
    lot = short_lot()

    contract, order = cas.close_order(
        ACCOUNT, lot, stock_position(lot), "AccountCleanup_t", 138.53
    )

    assert (contract.conId, contract.secType, contract.exchange, contract.currency) == (
        SHORT_ID,
        "STK",
        "SMART",
        "USD",
    )
    assert (order.action, order.totalQuantity, order.lmtPrice) == ("BUY", 100, 138.53)
    assert (order.tif, order.account, order.orderRef) == (
        "DAY",
        ACCOUNT,
        "AccountCleanup_t",
    )


class QuoteIB:
    def __init__(self, bid=141.23, ask=141.24, data_type=1):
        self.ticker = SimpleNamespace(bid=bid, ask=ask, marketDataType=data_type)
        self.cancelled = []

    def reqMarketDataType(self, kind):
        self.requested_type = kind

    async def qualifyContractsAsync(self, *contracts):
        return list(contracts)

    def reqMktData(self, contract, *args):
        return self.ticker

    def cancelMktData(self, contract):
        self.cancelled.append(contract.conId)


async def test_stock_quotes_reads_live_two_sided_quotes():
    ib = QuoteIB()

    quotes = await cas.stock_quotes(ib, [long_lot()])

    assert quotes == {LONG_ID: cas.recovered.Quote(bid=141.23, ask=141.24)}
    assert ib.cancelled == [LONG_ID]


async def test_stock_quotes_refuses_delayed_data():
    with pytest.raises(RuntimeError, match="live"):
        await cas.stock_quotes(QuoteIB(data_type=3), [long_lot()])


async def test_stock_quotes_refuses_a_one_sided_quote():
    with pytest.raises(RuntimeError):
        await cas.stock_quotes(QuoteIB(bid=float("nan")), [long_lot()])


class FakeTrade:
    def __init__(self, order, fill_quantity):
        self.order = order
        self.contract = SimpleNamespace(secType="STK")
        self.orderStatus = SimpleNamespace(
            status="Submitted", filled=0.0, avgFillPrice=0.0
        )
        self._fill_quantity = fill_quantity

    def isDone(self):
        return self.orderStatus.status in DONE

    def filled(self):
        return self.orderStatus.filled

    def execute(self, price):
        self.orderStatus.filled = float(self._fill_quantity)
        self.orderStatus.avgFillPrice = price
        if self._fill_quantity == self.order.totalQuantity:
            self.orderStatus.status = "Filled"


class OrderIB(QuoteIB):
    """Fills each order for `fill_quantity` shares at the quote as soon as it is placed."""

    def __init__(self, fill_quantity, journal_path, **quote):
        super().__init__(**quote)
        self.fill_quantity = fill_quantity
        self.journal_path = journal_path
        self.journal_at_submit = None
        self.trades = []

    def placeOrder(self, contract, order):
        self.journal_at_submit = self.journal_path.read_text()
        trade = FakeTrade(order, self.fill_quantity)
        trade.execute(self.ticker.bid if order.action == "SELL" else self.ticker.ask)
        self.trades.append(trade)
        return trade

    def cancelOrder(self, order):
        self.trades[-1].orderStatus.status = "Cancelled"

    async def reqAllOpenOrdersAsync(self):
        return []


async def test_close_lot_journals_the_intent_before_the_order_and_the_result_after(
    tmp_path,
):
    lot = long_lot()
    path = tmp_path / "journal.jsonl"
    ib = OrderIB(fill_quantity=500, journal_path=path)

    with path.open("x") as journal:
        filled = await cas.close_lot(ib, ACCOUNT, lot, stock_position(lot), journal)

    intent, result = (json.loads(line) for line in path.read_text().splitlines())
    assert filled == 500
    assert json.loads(ib.journal_at_submit) == intent
    assert (intent["action"], intent["shares"], intent["limit"]) == ("SELL", 500, 140.8)
    assert intent["intent"].startswith("AccountCleanup_")
    assert result == {
        "result": intent["intent"],
        "status": "Filled",
        "filled": 500,
        "avg_fill": 141.23,
    }


async def test_close_lot_cancels_the_rest_of_a_partial_fill(tmp_path):
    lot = long_lot()
    path = tmp_path / "journal.jsonl"
    ib = OrderIB(fill_quantity=300, journal_path=path)

    with path.open("x") as journal:
        filled = await cas.close_lot(ib, ACCOUNT, lot, stock_position(lot), journal)

    result = json.loads(path.read_text().splitlines()[-1])
    assert filled == 300
    assert (result["status"], result["filled"]) == ("Cancelled", 300)


def test_remaining_quantities_after_partial_and_full_closes():
    lots = [long_lot(), short_lot()]

    remaining = cas.expected_after(lots, {LONG_ID: 300, SHORT_ID: 100})

    assert remaining == {LONG_ID: 200, SHORT_ID: 0}


def test_plan_expiry_is_in_the_future_for_a_usable_plan(tmp_path):
    path = write_plan(
        tmp_path,
        [plan_row(long_lot())],
        valid_until=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    )

    _, valid_until = cas.load_plan(path)

    assert valid_until > datetime.now(UTC)
