"""scripts/buy_back_netted_short.py: buying back a short the account nets away."""

import importlib.util
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SCRIPT = SCRIPTS / "buy_back_netted_short.py"


def _load_script():
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("buy_back_netted_short", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(SCRIPTS))
    return module


bb = _load_script()

ACCOUNT = "DU0000001"
PUT_130 = 728893435
TODAY = date(2026, 12, 22)


def short(**changes):
    fields = {
        "name": "NVDA Jan15 130P short x1",
        "symbol": "NVDA",
        "con_id": PUT_130,
        "contracts": 1,
        "account_net": 0,
        "max_debit": 0.9,
        "evidence": "radar #269, netted against TastyAgent #56",
    }
    return bb.NettedShort(**{**fields, **changes})


def write_plan(tmp_path, shorts=None, valid_until=None):
    expiry = valid_until or (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    rows = shorts if shorts is not None else [short().__dict__]
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"valid_until": expiry, "shorts": rows}))
    return path


def option(**changes):
    fields = {
        "conId": PUT_130,
        "secType": "OPT",
        "symbol": "NVDA",
        "currency": "USD",
        "multiplier": "100",
        "lastTradeDateOrContractMonth": "20270115",
        "localSymbol": "NVDA  270115P00130000",
    }
    return SimpleNamespace(**{**fields, **changes})


def working(contract, action="SELL", account=ACCOUNT, done=False, order_id=2781):
    return SimpleNamespace(
        contract=contract,
        order=SimpleNamespace(
            action=action,
            account=account,
            orderId=order_id,
            orderRef="TastyAgent_TP_56",
        ),
        isDone=lambda: done,
    )


def combo(symbol, *con_ids):
    legs = [SimpleNamespace(conId=cid) for cid in con_ids]
    return SimpleNamespace(conId=0, secType="BAG", symbol=symbol, comboLegs=legs)


def test_plan_lists_the_shorts_and_its_expiry(tmp_path):
    lots, valid_until = bb.load_plan(write_plan(tmp_path))
    assert lots == [short()]
    assert valid_until.tzinfo is not None


@pytest.mark.parametrize(
    "change",
    [
        {"contracts": 0},
        {"contracts": -1},
        {"contracts": 1.5},
        {"account_net": 0.5},
        {"max_debit": 0},
        {"max_debit": float("inf")},
        {"evidence": ""},
        {"con_id": "728893435"},
    ],
)
def test_plan_with_a_bad_quantity_price_or_evidence_is_refused(tmp_path, change):
    with pytest.raises(ValueError, match="Invalid"):
        bb.load_plan(write_plan(tmp_path, [{**short().__dict__, **change}]))


def test_plan_must_name_each_contract_once_and_carry_a_zone(tmp_path):
    twice = [short().__dict__, short(name="again").__dict__]
    with pytest.raises(ValueError, match="once"):
        bb.load_plan(write_plan(tmp_path, twice))
    with pytest.raises(ValueError, match="timezone"):
        bb.load_plan(write_plan(tmp_path, valid_until="2026-12-22T20:45:00"))


def test_the_planned_us_option_is_accepted():
    bb.check_contract(short(), option(), TODAY)


@pytest.mark.parametrize(
    "change",
    [
        {"secType": "STK"},
        {"symbol": "AMD"},
        {"currency": "EUR"},
        {"multiplier": "10"},
        {"lastTradeDateOrContractMonth": "20261218"},
    ],
)
def test_a_contract_that_differs_from_the_plan_or_has_expired_is_refused(change):
    with pytest.raises(ValueError, match="differs|Expired"):
        bb.check_contract(short(), option(**change), TODAY)


def test_the_account_must_show_exactly_the_planned_net():
    held = {PUT_130: SimpleNamespace(position=1)}
    bb.check_account_net(short(account_net=1), held)
    bb.check_account_net(short(account_net=0), {})  # no row means flat
    with pytest.raises(ValueError, match="net"):
        bb.check_account_net(short(account_net=0), held)


def test_any_working_order_on_the_contract_is_reported():
    single = working(option(), "SELL")
    in_combo = working(combo("NVDA", PUT_130, 728893524), "SELL", order_id=2782)
    found = bb.orders_on_contract([short()], [single, in_combo], ACCOUNT)
    assert [trade.order.orderId for _, trade in found] == [2781, 2782]


def test_a_combination_without_legs_on_the_same_symbol_counts_as_in_the_way():
    unknown = working(combo("NVDA"))
    assert bb.orders_on_contract([short()], [unknown], ACCOUNT)


def test_finished_foreign_and_unrelated_orders_are_ignored():
    orders = [
        working(option(), done=True),
        working(option(), account="DU9999999"),
        working(option(conId=1, symbol="AMD")),
        working(combo("AMD")),
    ]
    assert bb.orders_on_contract([short()], orders, ACCOUNT) == []


def test_the_limit_is_the_ask_and_never_above_the_cap():
    assert bb.limit_price(short(max_debit=0.9), bb.recovered.Quote(0.70, 0.78)) == 0.78
    with pytest.raises(ValueError, match="above"):
        bb.limit_price(short(max_debit=0.75), bb.recovered.Quote(0.70, 0.78))


def test_the_order_buys_the_planned_contracts_for_the_day():
    contract, order = bb.buy_order(ACCOUNT, short(contracts=2), option(), "ref-1", 0.78)
    assert contract.conId == PUT_130
    assert (order.action, order.totalQuantity, order.lmtPrice) == ("BUY", 2, 0.78)
    assert (order.tif, order.account, order.orderRef) == ("DAY", ACCOUNT, "ref-1")


def test_buying_back_raises_the_account_net_by_the_fills():
    lots = [short(account_net=0, contracts=2)]
    assert bb.expected_after(lots, {PUT_130: 2}) == {PUT_130: 2}
    assert bb.expected_after(lots, {PUT_130: 1}) == {PUT_130: 1}
    assert bb.expected_after(lots, {}) == {PUT_130: 0}


async def test_the_intent_is_journaled_before_the_order_and_the_result_after(
    tmp_path, monkeypatch
):
    events = []
    journal_path = tmp_path / "journal.jsonl"

    async def quotes(ib, con_ids):
        return {PUT_130: bb.recovered.Quote(0.70, 0.78)}

    async def settle(ib, trade, requested):
        events.append(("settle", len(journal_path.read_text().splitlines())))
        trade.orderStatus.status, trade.orderStatus.avgFillPrice = "Filled", 0.77
        return float(requested)

    def place(contract, order):
        events.append(("place", len(journal_path.read_text().splitlines())))
        status = SimpleNamespace(status="Submitted", avgFillPrice=0.0)
        return SimpleNamespace(contract=contract, order=order, orderStatus=status)

    monkeypatch.setattr(bb.recovered, "leg_quotes", quotes)
    monkeypatch.setattr(bb.recovered, "settle", settle)
    ib = SimpleNamespace(placeOrder=place)

    with journal_path.open("x") as journal:
        filled = await bb.buy_back(ib, ACCOUNT, short(), option(), journal)

    intent, result = map(json.loads, journal_path.read_text().splitlines())
    assert filled == 1.0
    assert events == [("place", 1), ("settle", 1)]
    assert intent["action"] == "BUY" and intent["limit"] == 0.78
    assert intent["intent"].startswith("AccountCleanup_")
    assert result == {
        "result": intent["intent"],
        "status": "Filled",
        "filled": 1.0,
        "avg_fill": 0.77,
    }
