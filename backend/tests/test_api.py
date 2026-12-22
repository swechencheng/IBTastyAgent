from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from tastyagent.api.app import create_app
from tastyagent.api.runtime import Runtime
from tastyagent.config import TradingMode
from tastyagent.db.session import init_db
from tastyagent.portfolio.ledger import Ledger
from tastyagent.settings import Settings

from .conftest import make_candidate, make_iron_condor


def shared_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    init_db(engine)
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


class FakePlacer:
    async def __call__(self, trade):
        return f"ORD{trade.id}"


def seed_open_and_closed(sf):
    lg = Ledger(sf())
    d = lg.record_decision(TradingMode.SANDBOX, "seeded", 2)
    c = make_candidate(max_profit=250.0)
    t_open = lg.record_planned(c, 1, "open it", TradingMode.SANDBOX, d)
    lg.mark_open(t_open)
    lg.update_mark(t_open, 150.0)  # unrealized +100
    t_win = lg.record_planned(c, 1, "winner", TradingMode.SANDBOX, d)
    lg.mark_open(t_win)
    lg.close_trade(t_win, 100.0, "50% target")  # realized +150


def sandbox_client():
    sf = shared_factory()
    seed_open_and_closed(sf)
    return TestClient(
        create_app(sf, Runtime(mode=TradingMode.SANDBOX, starting_capital=1_000_000))
    )


def close_open_lots(sf):
    ledger = Ledger(sf())
    for lot in ledger.open_trades():
        ledger.close_trade(lot, 100.0, "closed before reset")


def test_status():
    r = sandbox_client().get("/api/status")
    assert r.status_code == 200
    assert r.json()["mode"] == "sandbox"


def test_trades_positions_closed():
    c = sandbox_client()
    assert len(c.get("/api/trades").json()) == 2
    pos = c.get("/api/positions").json()
    assert len(pos) == 1
    p0 = pos[0]
    assert "net_delta" in p0
    assert "average_price" in p0
    assert "market_price" in p0
    assert "pnl_pct" in p0
    assert "change_pct" in p0
    assert "dte" in p0
    assert "dte_remaining" in p0
    assert isinstance(p0["dte"], int)
    assert p0["dte"] >= 0
    assert len(p0["legs"]) > 0
    leg0 = p0["legs"][0]
    assert "occ_symbol" in leg0
    assert "position_size" in leg0
    assert "average_price" in leg0
    assert "market_price" in leg0
    assert "change_pct" in leg0
    assert "pnl_pct" in leg0
    assert len(c.get("/api/trades/closed").json()) == 1


def test_trade_dte_dynamic():
    from datetime import date, timedelta
    from tastyagent.db.models import Trade, TradeLeg

    today = date.today()
    trade = Trade(
        symbol="SPY",
        strategy="iron_condor",
        dte_at_entry=45,
        legs=[
            TradeLeg(option_type="put", strike=500.0, expiration=today + timedelta(days=12), action="sell_to_open", quantity=1),
            TradeLeg(option_type="call", strike=550.0, expiration=today + timedelta(days=12), action="sell_to_open", quantity=1),
        ],
    )
    assert trade.dte == 12
    assert trade.dte_remaining == 12

    # Expired leg returns 0
    trade_expired = Trade(
        symbol="SPY",
        strategy="iron_condor",
        dte_at_entry=45,
        legs=[
            TradeLeg(option_type="put", strike=500.0, expiration=today - timedelta(days=2), action="sell_to_open", quantity=1),
        ],
    )
    assert trade_expired.dte == 0
    assert trade_expired.dte_remaining == 0

    # No legs falls back to dte_at_entry
    trade_no_legs = Trade(symbol="SPY", strategy="iron_condor", dte_at_entry=35, legs=[])
    assert trade_no_legs.dte == 35



def test_pnl():
    j = sandbox_client().get("/api/pnl").json()
    assert j["unrealized_pnl"] == 100.0
    assert j["realized_pnl"] == 150.0
    assert j["wins"] == 1
    assert j["starting_capital"] == 1_000_000


def test_benchmark_empty_ok():
    j = sandbox_client().get("/api/benchmark").json()
    assert j["strategy_return_pct"] == 0.0  # no equity snapshots seeded


def test_benchmark_with_snapshots():
    from datetime import datetime, timedelta, timezone

    from tastyagent.db.models import EquitySnapshot

    sf = shared_factory()
    s = sf()
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    s.add(EquitySnapshot(ts=base, net_liq=1_000_000.0, sp500_close=500.0))
    s.add(
        EquitySnapshot(
            ts=base + timedelta(days=1), net_liq=1_050_000.0, sp500_close=510.0
        )
    )
    s.commit()
    client = TestClient(create_app(sf, Runtime(mode=TradingMode.SANDBOX)))

    j = client.get("/api/benchmark").json()
    assert round(j["strategy_return_pct"], 4) == 0.05  # 1.00M -> 1.05M
    assert round(j["sp500_return_pct"], 4) == 0.02  # 500 -> 510
    assert len(j["strategy_curve"]) == 2 and len(j["sp500_curve"]) == 2
    assert j["sp500_curve"][0]["value"] == 1_000_000.0  # S&P rebased to start capital
    assert j["strategy_curve"][0]["ts"] == "2026-01-01T00:00:00+00:00"
    assert j["sp500_curve"][0]["ts"] == "2026-01-01T00:00:00+00:00"
    assert j["use_custom_working_capital"] is True


def test_benchmark_when_custom_working_capital_disabled():
    from datetime import datetime, timezone
    from tastyagent.db.models import EquitySnapshot

    sf = shared_factory()
    s = sf()
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    s.add(EquitySnapshot(ts=base, net_liq=10_000.0, sp500_close=500.0))
    s.commit()
    rt = Runtime(mode=TradingMode.SANDBOX, use_custom_working_capital=False)
    client = TestClient(create_app(sf, rt))

    j = client.get("/api/benchmark").json()
    assert j["use_custom_working_capital"] is False
    assert j["sp500_curve"] == []
    assert j["outperformance_pct"] is None
    assert len(j["strategy_curve"]) == 1
    assert j["strategy_curve"][0]["value"] == 10_000.0
    assert j["strategy_curve"][0]["ts"] == "2026-01-01T00:00:00+00:00"


def test_benchmark_recalculates_both_curves_on_working_capital_change():
    from datetime import datetime, timedelta, timezone
    from tastyagent.db.models import EquitySnapshot

    sf = shared_factory()
    s = sf()
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    s.add(EquitySnapshot(ts=base, net_liq=15_000.0, realized_pnl_cum=0.0, unrealized_pnl=0.0, sp500_close=500.0))
    s.add(
        EquitySnapshot(
            ts=base + timedelta(days=1),
            net_liq=15_500.0,
            realized_pnl_cum=500.0,
            unrealized_pnl=0.0,
            sp500_close=510.0,
        )
    )
    s.commit()
    rt = Runtime(mode=TradingMode.SANDBOX, starting_capital=15_000.0, use_custom_working_capital=True)
    client = TestClient(create_app(sf, rt))

    j1 = client.get("/api/benchmark").json()
    assert j1["strategy_curve"][0]["value"] == 15_000.0
    assert j1["strategy_curve"][1]["value"] == 15_500.0
    assert j1["sp500_curve"][0]["value"] == 15_000.0
    assert j1["sp500_curve"][1]["value"] == 15_300.0  # 15000 * 510/500

    # Now update working capital to 20,000
    res = client.put("/api/settings", json={"working_capital": 20_000.0})
    assert res.status_code == 200

    # Both curves must now be recalculated based on 20,000!
    j2 = client.get("/api/benchmark").json()
    assert j2["strategy_curve"][0]["value"] == 20_000.0
    assert j2["strategy_curve"][1]["value"] == 20_500.0  # 20000 + 500 PnL
    assert j2["sp500_curve"][0]["value"] == 20_000.0
    assert j2["sp500_curve"][1]["value"] == 20_400.0  # 20000 * 510/500
    assert round(j2["strategy_return_pct"], 4) == 0.025  # 500 / 20000 = +2.5%
    assert round(j2["sp500_return_pct"], 4) == 0.02  # +2.0%
    assert round(j2["outperformance_pct"], 4) == 0.005  # +0.5%


def test_mode_and_kill_switch():
    c = sandbox_client()
    assert (
        c.post("/api/kill-switch", json={"engaged": True}).json()["kill_switch"] is True
    )
    j = c.post("/api/mode", json={"mode": "live_approval"}).json()
    assert j["mode"] == "live_approval" and j["requires_approval"] is True
    assert c.post("/api/mode", json={"mode": "bogus"}).status_code == 400


def test_approval_flow():
    sf = shared_factory()
    lg = Ledger(sf())
    d = lg.record_decision(TradingMode.LIVE_APPROVAL, "", 1)
    lg.record_planned(make_candidate(), 1, "pending", TradingMode.LIVE_APPROVAL, d)
    client = TestClient(
        create_app(sf, Runtime(mode=TradingMode.LIVE_APPROVAL, placer=FakePlacer()))
    )

    pending = client.get("/api/approvals").json()
    assert len(pending) == 1
    tid = pending[0]["id"]
    res = client.post(f"/api/approvals/{tid}/approve").json()
    assert res["action"] == "placed"
    assert client.get("/api/approvals").json() == []  # no longer pending


def test_approval_rechecks_vix_for_a_previously_queued_iron_condor(monkeypatch):
    sf = shared_factory()
    with sf() as session:
        lg = Ledger(session)
        trade_id = lg.record_planned(
            make_iron_condor(), 1, "pending", TradingMode.LIVE_APPROVAL
        ).id
    placer = AsyncMock(return_value="ORD1")
    data_session = object()
    broker = SimpleNamespace(
        data_ib=data_session,
        active_trading_ib=None,
        cached_cash_summary=lambda: None,
        get_account_cash_summary=AsyncMock(
            return_value=SimpleNamespace(cushion=0.80)
        ),
    )
    read_vix = AsyncMock(side_effect=[30.251, 30.25])
    monkeypatch.setattr("tastyagent.ibkr.marketdata.get_vix_level", read_vix)
    client = TestClient(
        create_app(sf, Runtime(mode=TradingMode.LIVE_APPROVAL, placer=placer), client=broker)
    )

    settings = client.put(
        "/api/settings", json={"strategy": {"max_iron_condor_entry_vix": 30.25}}
    )
    assert settings.status_code == 200

    blocked = client.post(f"/api/approvals/{trade_id}/approve")
    assert blocked.status_code == 409
    assert "iron condor" in blocked.json()["detail"]
    placer.assert_not_awaited()

    allowed = client.post(f"/api/approvals/{trade_id}/approve")
    assert allowed.status_code == 200
    assert allowed.json()["action"] == "placed"
    assert placer.await_count == 1
    assert [call.args for call in read_vix.await_args_list] == [(data_session,), (data_session,)]


def test_connection_endpoint():
    c = sandbox_client()
    r = c.get("/api/connection")
    assert r.status_code == 200
    assert r.json()["status"] == "disconnected"


def test_status_with_client_connection():
    from unittest.mock import MagicMock
    from tastyagent.ibkr.client import ConnectionStatus

    sf = shared_factory()
    mock_client = MagicMock()
    mock_client.connection_status = ConnectionStatus(
        real_connected=True,
        paper_connected=True,
        status="connected",
        detail="All gateways online (Paper + Live Data)",
    )
    app = create_app(
        sf,
        Runtime(mode=TradingMode.SANDBOX, starting_capital=1_000_000),
        client=mock_client,
    )
    client = TestClient(app)
    r = client.get("/api/status")
    assert r.status_code == 200
    conn = r.json()["connection"]
    assert conn is not None
    assert conn["status"] == "connected"
    assert conn["real_connected"] is True
    assert conn["paper_connected"] is True

    r_conn = client.get("/api/connection")
    assert r_conn.status_code == 200
    assert r_conn.json()["status"] == "connected"


def test_pnl_sync_endpoint():
    from unittest.mock import MagicMock

    sf = shared_factory()
    seed_open_and_closed(sf)
    mock_client = MagicMock()
    mock_ib = MagicMock()
    mock_ib.isConnected.return_value = True
    mock_ib.trades.return_value = []
    mock_ib.positions.return_value = []
    mock_ib.portfolio.return_value = []
    mock_client.active_trading_ib = mock_ib
    mock_client.data_ib = mock_ib

    app = create_app(
        sf,
        Runtime(mode=TradingMode.SANDBOX, starting_capital=1_000_000),
        client=mock_client,
    )
    client = TestClient(app)
    r = client.post("/api/pnl/sync")
    assert r.status_code == 200
    data = r.json()
    assert "reconciled" in data
    assert "marks_updated" in data
    assert "unrealized_pnl" in data


def test_sandbox_reset_endpoint():
    from unittest.mock import MagicMock
    from tastyagent.db.models import EquitySnapshot, Decision, Trade

    sf = shared_factory()
    seed_open_and_closed(sf)
    close_open_lots(sf)

    # Seed equity snapshot
    s = sf()
    s.add(EquitySnapshot(net_liq=10500.0, realized_pnl_cum=500.0, unrealized_pnl=0.0))
    s.commit()
    s.close()

    mock_client = MagicMock()
    mock_ib = MagicMock()
    mock_ib.isConnected.return_value = True

    mock_trade1 = MagicMock()
    mock_trade1.order.orderId = 101
    mock_trade1.order.orderRef = "TastyAgent_TP_1"

    mock_trade2 = MagicMock()
    mock_trade2.order.orderId = 102
    mock_trade2.order.orderRef = "Manual_order"

    mock_ib.openTrades.return_value = [mock_trade1, mock_trade2]
    mock_client.active_trading_ib = mock_ib

    app = create_app(
        sf,
        Runtime(mode=TradingMode.SANDBOX, starting_capital=15_000),
        client=mock_client,
    )
    client = TestClient(app)

    # Verify data exists before reset
    assert client.get("/api/positions").json() == []
    assert len(client.get("/api/trades").json()) == 2
    assert len(client.get("/api/activity").json()) == 1

    # Call reset
    r = client.post("/api/sandbox/reset")
    assert r.status_code == 200
    res = r.json()
    assert res["status"] == "ok"
    assert res["trades_deleted"] == 2
    assert res["decisions_deleted"] == 1
    assert res["orders_cancelled"] == 1
    assert res["archive_path"] is None  # an in-memory ledger has no file to keep

    # Verify cancelOrder was called for TastyAgent order only
    mock_ib.cancelOrder.assert_called_once_with(mock_trade1.order)

    # Verify everything in the ledger is zeroed out
    assert client.get("/api/positions").json() == []
    assert client.get("/api/trades").json() == []
    assert client.get("/api/trades/closed").json() == []
    assert client.get("/api/activity").json() == []

    pnl = client.get("/api/pnl").json()
    assert pnl["realized_pnl"] == 0.0
    assert pnl["unrealized_pnl"] == 0.0
    assert pnl["open_count"] == 0
    assert pnl["closed_count"] == 0
    assert pnl["starting_capital"] == 15_000


def test_sandbox_reset_is_refused_while_a_lot_is_open():
    from unittest.mock import MagicMock

    sf = shared_factory()
    seed_open_and_closed(sf)
    working_tp = MagicMock()
    working_tp.order.orderRef = "TastyAgent_TP_1"
    broker = MagicMock()
    broker.active_trading_ib.isConnected.return_value = True
    broker.active_trading_ib.openTrades.return_value = [working_tp]
    client = TestClient(
        create_app(
            sf, Runtime(mode=TradingMode.SANDBOX, starting_capital=15_000), client=broker
        )
    )
    held = client.get("/api/positions").json()[0]["id"]

    refused = client.post("/api/sandbox/reset")

    assert refused.status_code == 409
    assert f"#{held}" in refused.json()["detail"]
    broker.active_trading_ib.cancelOrder.assert_not_called()
    assert len(client.get("/api/trades").json()) == 2


def test_sandbox_reset_archives_the_ledger_file_before_wiping_it(tmp_path):
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    ledger_file = tmp_path / "ledger.db"
    engine = create_engine(
        f"sqlite:///{ledger_file}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    init_db(engine)
    sf = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    seed_open_and_closed(sf)
    close_open_lots(sf)
    client = TestClient(
        create_app(sf, Runtime(mode=TradingMode.SANDBOX, starting_capital=15_000))
    )

    done = client.post("/api/sandbox/reset")

    assert done.status_code == 200
    archive = Path(done.json()["archive_path"])
    assert archive.parent == tmp_path / "archive"
    with closing(sqlite3.connect(archive)) as kept:
        assert kept.execute("select count(*) from trades").fetchone() == (2,)
    assert client.get("/api/trades").json() == []


def take_profit_app(monkeypatch=None):
    """An app over one verified open lot whose take-profit works at the test broker."""
    from unittest.mock import MagicMock

    from ib_async import Contract, LimitOrder, OrderStatus
    from ib_async import Trade as BrokerTrade

    sf = shared_factory()
    ledger = Ledger(sf())
    lot = ledger.record_planned(make_candidate(), 1, "held", TradingMode.SANDBOX)
    lot.execution_verified = True
    ledger.mark_open(lot)
    lot.tp_order_id = "9"
    ledger.s.commit()

    order = LimitOrder(
        "SELL",
        1,
        -1,
        orderId=9,
        clientId=55,
        orderRef=f"TastyAgent_TP_{lot.id}",
        account="DU1",
    )
    resting = BrokerTrade(
        Contract(secType="BAG", symbol=lot.symbol), order, OrderStatus(status="Submitted")
    )
    book = [resting]
    ib = MagicMock()
    ib.isConnected.return_value = True
    ib.client.clientId = 55
    ib.managedAccounts.return_value = ["DU1"]
    ib.fills.return_value = []
    ib.reqAllOpenOrdersAsync = AsyncMock(side_effect=lambda: list(book))
    ib.qualifyContractsAsync = AsyncMock()

    def cancel(_):
        resting.orderStatus.status = "Cancelled"
        book.clear()

    def place(contract, new_order):
        new_order.orderId, new_order.permId = 10, 1010
        return SimpleNamespace(
            contract=contract,
            order=new_order,
            orderStatus=OrderStatus(status="Submitted"),
            fills=[],
        )

    ib.cancelOrder.side_effect = cancel
    ib.placeOrder.side_effect = place
    broker = MagicMock()
    broker.active_trading_ib = ib
    broker.data_ib = ib
    app = create_app(
        sf, Runtime(mode=TradingMode.SANDBOX, starting_capital=1_000_000), client=broker
    )
    return TestClient(app), app, sf, lot.id, ib


def lot_take_profit(sf, lot_id):
    from tastyagent.db.models import Trade

    return sf().get(Trade, lot_id).tp_order_id


def test_take_profit_hold_cancels_the_order_and_release_attaches_a_new_one():
    from tastyagent.execution.tp_suspension import suspended_until

    client, _, sf, lot_id, ib = take_profit_app()

    held = client.post(f"/api/trades/{lot_id}/take-profit/suspend?minutes=15")

    assert held.status_code == 200
    assert held.json()["cancelled_order_id"] == "9"
    assert held.json()["suspended_until"] is not None
    ib.cancelOrder.assert_called_once()
    assert lot_take_profit(sf, lot_id) is None
    assert suspended_until(sf(), lot_id) is not None

    released = client.post(f"/api/trades/{lot_id}/take-profit/resume")

    assert released.status_code == 200
    assert released.json()["suspended_until"] is None
    assert released.json()["tp_order_id"] == "10"
    assert suspended_until(sf(), lot_id) is None
    assert lot_take_profit(sf, lot_id) == "10"


def test_take_profit_hold_is_refused_for_unknown_and_closed_lots():
    client = sandbox_client()
    assert client.post("/api/trades/999/take-profit/suspend").status_code == 404
    closed = next(
        t["id"] for t in client.get("/api/trades").json() if t["status"] == "closed"
    )
    assert client.post(f"/api/trades/{closed}/take-profit/suspend").status_code == 409


def test_take_profit_hold_needs_the_broker_and_a_sane_duration():
    client = sandbox_client()
    held = next(
        t["id"] for t in client.get("/api/trades").json() if t["status"] == "open"
    )
    assert client.post(f"/api/trades/{held}/take-profit/suspend").status_code == 503
    too_long = client.post(f"/api/trades/{held}/take-profit/suspend?minutes=100000")
    assert too_long.status_code == 422


def test_take_profit_hold_waits_for_a_running_cycle():
    from tastyagent.execution.tp_suspension import suspended_until

    client, app, sf, lot_id, ib = take_profit_app()
    app.state.order_lock = SimpleNamespace(locked=lambda: True)

    busy = client.post(f"/api/trades/{lot_id}/take-profit/suspend")

    assert busy.status_code == 409
    ib.cancelOrder.assert_not_called()
    assert suspended_until(sf(), lot_id) is None


def test_take_profit_hold_is_withdrawn_when_the_cancel_is_unconfirmed(monkeypatch):
    from tastyagent.execution import roll_orders
    from tastyagent.execution.tp_suspension import suspended_until

    client, _, sf, lot_id, _ = take_profit_app()
    monkeypatch.setattr(
        roll_orders,
        "cancel_take_profit",
        AsyncMock(side_effect=roll_orders.RollBlocked("cancel is unconfirmed")),
    )

    failed = client.post(f"/api/trades/{lot_id}/take-profit/suspend")

    assert failed.status_code == 409
    assert "unconfirmed" in failed.json()["detail"]
    assert suspended_until(sf(), lot_id) is None
    assert lot_take_profit(sf, lot_id) == "9"


def test_settings_api_rejects_a_walk_interval_beyond_the_cap(tmp_path):
    # Arrange
    engine = create_engine(f"sqlite:///{tmp_path / 'api.db'}")
    init_db(engine)
    client = TestClient(
        create_app(sessionmaker(bind=engine), Runtime(mode=TradingMode.SANDBOX))
    )

    # Act
    res = client.put("/api/settings", json={"ibkr": {"walk_interval": 900}})

    # Assert
    assert res.status_code == 400
    assert "walk_interval" in res.text


def test_settings_file_rejects_a_walk_interval_beyond_the_cap(monkeypatch):
    monkeypatch.setenv("IBKR_WALK_INTERVAL", "900")

    with pytest.raises(ValidationError):
        Settings()

