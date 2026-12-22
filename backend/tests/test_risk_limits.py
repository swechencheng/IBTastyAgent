from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tastyagent.api.runtime import Runtime
from tastyagent.config import RiskLimits, TradingMode, resolve_symbol_theme
from tastyagent.db.session import in_memory_session
from tastyagent.ibkr.marketdata import get_underlying_daily_return
from tastyagent.models import Action, OptionType, Strategy
from tastyagent.portfolio.ledger import Ledger
from tastyagent.risk.entry import account_overlap, check_order_entry
from tastyagent.risk.limits import PortfolioState, check_new_entry

from .conftest import make_candidate, make_leg

LIMITS = RiskLimits()


def healthy_state(**overrides) -> PortfolioState:
    defaults = dict(
        net_liq=100_000.0,
        bp_used=10_000.0,
        open_positions=3,
        positions_for_symbol=0,
        realized_pnl_today=0.0,
        consecutive_losses=0,
    )
    defaults.update(overrides)
    return PortfolioState(**defaults)


def test_healthy_entry_allowed():
    assert check_new_entry("SPY", 2000.0, healthy_state(), LIMITS).ok


def test_kill_switch_blocks():
    limits = replace(LIMITS, kill_switch=True)
    res = check_new_entry("SPY", 2000.0, healthy_state(), limits)
    assert not res.ok
    assert any("kill switch" in v for v in res.violations)


def test_max_positions_blocks():
    res = check_new_entry("SPY", 2000.0, healthy_state(open_positions=15), LIMITS)
    assert not res.ok


def test_symbol_concentration_blocks():
    res = check_new_entry("SPY", 2000.0, healthy_state(positions_for_symbol=2), LIMITS)
    assert not res.ok


def test_total_bp_cap_blocks():
    # 39k used + 2k new = 41k > 40% of 100k
    res = check_new_entry("SPY", 2000.0, healthy_state(bp_used=39_000.0), LIMITS)
    assert not res.ok
    assert any("BP" in v for v in res.violations)


def test_daily_loss_halt_blocks():
    res = check_new_entry(
        "SPY", 2000.0, healthy_state(realized_pnl_today=-3_500.0), LIMITS
    )
    assert not res.ok


def test_consecutive_loss_halt_blocks():
    res = check_new_entry("SPY", 2000.0, healthy_state(consecutive_losses=5), LIMITS)
    assert not res.ok


def test_live_cushion_below_threshold_blocks():
    # In live mode, cushion of 28% (< 30% min) blocks new entries
    state = healthy_state(is_live=True, cushion=0.28)
    res = check_new_entry("SPY", 2000.0, state, LIMITS)
    assert not res.ok
    assert any("cushion" in v for v in res.violations)


def test_live_cushion_above_threshold_allows():
    # In live mode, cushion of 35% (>= 30% min) allows new entries
    state = healthy_state(is_live=True, cushion=0.35)
    res = check_new_entry("SPY", 2000.0, state, LIMITS)
    assert res.ok


def test_sandbox_mode_ignores_low_cushion():
    # In sandbox mode (is_live=False), cushion < 30% does not block
    state = healthy_state(is_live=False, cushion=0.20)
    res = check_new_entry("SPY", 2000.0, state, LIMITS)
    assert res.ok


def test_anti_averaging_down_blocks_losing_symbol():
    state = healthy_state(losing_symbols=frozenset({"NFLX"}))
    res_losing = check_new_entry("NFLX", 2000.0, state, LIMITS)
    assert not res_losing.ok
    assert any("anti-averaging-down" in v for v in res_losing.violations)

    res_other = check_new_entry("SPY", 2000.0, state, LIMITS)
    assert res_other.ok


def test_spread_bp_limit_blocks():
    # 19k spread BP used on 100k net liq, max spread BP is 20% (20k).
    # Adding 2k spread = 21k > 20k -> blocked
    state = healthy_state(bp_used=19_000.0, spread_bp_used=19_000.0)
    res = check_new_entry(
        "SPY", 2000.0, state, LIMITS, is_defined_risk=True
    )
    assert not res.ok
    assert any("projected spread BP" in v for v in res.violations)


def test_undefined_bp_limit_blocks():
    # 39k undefined BP used on 100k net liq, max undefined BP is 40% (40k).
    # Adding 2k undefined = 41k > 40k -> blocked
    state = healthy_state(bp_used=39_000.0, undefined_bp_used=39_000.0)
    res = check_new_entry(
        "SPY", 2000.0, state, LIMITS, is_defined_risk=False
    )
    assert not res.ok
    assert any("projected undefined-risk BP" in v for v in res.violations)


def test_directional_overlap_blocks_same_short_side_but_allows_opposite():
    state = healthy_state(
        positions_for_symbol=1,
        short_put_symbols=frozenset({"INTC"}),
    )
    # Adding another short-put trade (PCS / Naked Put / IC) on INTC is blocked
    blocked_put = check_new_entry(
        "INTC", 1000.0, state, LIMITS, has_short_put=True, has_short_call=False
    )
    assert not blocked_put.ok
    assert any("directional overlap" in v and "short-put" in v for v in blocked_put.violations)

    # Adding an opposite-side Call Credit Spread on INTC is still allowed
    allowed_call = check_new_entry(
        "INTC",
        365.0,
        state,
        LIMITS,
        is_defined_risk=True,
        has_short_put=False,
        has_short_call=True,
    )
    assert allowed_call.ok

    # An existing Iron Condor (both short put & short call) blocks any new trade on INTC
    ic_state = healthy_state(
        positions_for_symbol=1,
        short_put_symbols=frozenset({"INTC"}),
        short_call_symbols=frozenset({"INTC"}),
    )
    assert not check_new_entry("INTC", 365.0, ic_state, LIMITS, has_short_call=True).ok


def test_falling_knife_guard_blocks_short_put_at_minus_five_pct_allows_ccs():
    state = healthy_state(symbol_daily_returns={"INTC": -0.0722, "NVDA": -0.05, "AMD": -0.049})

    # <= -5.0% blocks short-put entries (PCS, NP, IC, Strangle)
    res_intc = check_new_entry("INTC", 1000.0, state, LIMITS, has_short_put=True)
    assert not res_intc.ok
    assert any("falling-knife guard" in v for v in res_intc.violations)

    res_nvda_boundary = check_new_entry("NVDA", 500.0, state, LIMITS, has_short_put=True)
    assert not res_nvda_boundary.ok

    # Bearish Call Credit Spread (no short put) on -7.22% drop remains allowed
    res_ccs = check_new_entry(
        "INTC", 365.0, state, LIMITS, is_defined_risk=True, has_short_put=False, has_short_call=True
    )
    assert res_ccs.ok

    # -4.9% (> -5.0%) remains allowed
    assert check_new_entry("AMD", 500.0, state, LIMITS, has_short_put=True).ok


def test_correlated_theme_bullish_bp_cap_blocks_excess_semis_and_crypto():
    assert resolve_symbol_theme("NVDA") == "semiconductors"
    assert resolve_symbol_theme("IBIT") == "crypto"
    assert resolve_symbol_theme("SPY") is None

    # 18k short-put BP already in semiconductors on 100k net_liq (max 20% = 20k)
    state = healthy_state(
        bp_used=18_000.0,
        theme_bullish_bp_used={"semiconductors": 18_000.0},
    )
    # Another 3k short-put in INTC (same semiconductors theme -> 21% > 20%) is blocked
    res_semi = check_new_entry(
        "INTC", 3000.0, state, LIMITS, is_defined_risk=False, has_short_put=True
    )
    assert not res_semi.ok
    assert any("theme concentration: semiconductors" in v for v in res_semi.violations)

    # Bearish Call Credit Spread in semiconductors (no short put) is NOT blocked by bullish theme cap
    res_semi_ccs = check_new_entry(
        "AMD", 1500.0, state, LIMITS, is_defined_risk=True, has_short_put=False, has_short_call=True
    )
    assert res_semi_ccs.ok

    # Short-put in an unrelated theme (crypto) or ungrouped index (SPY) is allowed
    assert check_new_entry("IBIT", 2000.0, state, LIMITS, has_short_put=True).ok
    assert check_new_entry("SPY", 2000.0, state, LIMITS, has_short_put=True).ok

    # Custom theme override moves a symbol into a custom bucket
    custom_limits = replace(LIMITS, custom_theme_groups="ai_hw:NVDA,VERT")
    assert resolve_symbol_theme("VERT", custom_limits.custom_theme_groups) == "ai_hw"
    assert resolve_symbol_theme("NVDA", custom_limits.custom_theme_groups) == "ai_hw"


def test_portfolio_long_delta_cap_blocks_bullish_addition_allows_bearish_hedge():
    # 48k positive Dollar Delta on 100k net_liq (max 50% = 50k)
    state = healthy_state(portfolio_dollar_delta=48_000.0)

    # Adding +3,000 Dollar Delta -> 51.0% > 50% -> blocked
    res_long = check_new_entry(
        "SPY", 1000.0, state, LIMITS, has_short_put=True, incremental_dollar_delta=3000.0
    )
    assert not res_long.ok
    assert any("portfolio long delta" in v for v in res_long.violations)

    # Even when portfolio is already at 55k (> 50%), a delta-reducing CCS (-2,500) is ALLOWED
    over_state = healthy_state(portfolio_dollar_delta=55_000.0)
    res_hedge = check_new_entry(
        "GOOGL",
        1000.0,
        over_state,
        LIMITS,
        is_defined_risk=True,
        has_short_call=True,
        incremental_dollar_delta=-2500.0,
    )
    assert res_hedge.ok


def test_order_time_check_enforces_overlap_drop_theme_and_delta():
    ledger = Ledger(in_memory_session())
    rt = Runtime(mode=TradingMode.SANDBOX, starting_capital=15_000.0)

    # Open an existing INTC Iron Condor (#101 analog)
    ic = make_candidate(
        symbol="INTC",
        strategy=Strategy.IRON_CONDOR,
        legs=(
            make_leg(OptionType.PUT, 52.5, Action.SELL_TO_OPEN, -0.29),
            make_leg(OptionType.PUT, 47.0, Action.BUY_TO_OPEN, -0.18),
            make_leg(OptionType.CALL, 67.5, Action.SELL_TO_OPEN, 0.33),
            make_leg(OptionType.CALL, 70.0, Action.BUY_TO_OPEN, 0.28),
        ),
        net_credit=196.0,
        max_profit=196.0,
        max_loss=354.0,
        buying_power_reduction=354.0,
        underlying_price=58.5,
    )
    t_ic = ledger.record_planned(ic, 1, "existing ic", TradingMode.SANDBOX)
    t_ic.execution_verified = True
    ledger.mark_open(t_ic)

    # Pending INTC $50 Naked Put (#493 analog) on a -7.22% day
    np_cand = make_candidate(
        symbol="INTC",
        strategy=Strategy.NAKED_PUT,
        legs=(make_leg(OptionType.PUT, 50.0, Action.SELL_TO_OPEN, -0.19),),
        net_credit=174.0,
        max_profit=174.0,
        buying_power_reduction=1000.0,
        underlying_price=58.5,
    )
    t_np = ledger.record_planned(np_cand, 1, "new np", TradingMode.SANDBOX)

    with pytest.raises(ValueError, match="directional overlap.*falling-knife guard"):
        check_order_entry(
            ledger,
            t_np,
            rt,
            15_000.0,
            spot_prices={"INTC": 58.51},
            symbol_daily_returns={"INTC": -0.0722},
        )


def nvda_put_spread(short_strike, long_strike):
    return make_candidate(
        symbol="NVDA",
        strategy=Strategy.PUT_CREDIT_SPREAD,
        legs=(
            make_leg(OptionType.PUT, short_strike, Action.SELL_TO_OPEN, -0.20),
            make_leg(OptionType.PUT, long_strike, Action.BUY_TO_OPEN, -0.10),
        ),
        net_credit=100.0,
        max_profit=100.0,
        max_loss=400.0,
        buying_power_reduction=400.0,
        underlying_price=150.0,
    )


def test_order_time_check_refuses_a_leg_another_lot_holds_the_other_way():
    ledger = Ledger(in_memory_session())
    rt = Runtime(mode=TradingMode.SANDBOX, starting_capital=15_000.0)
    held = ledger.record_planned(
        nvda_put_spread(135.0, 130.0), 1, "held", TradingMode.SANDBOX
    )
    held.execution_verified = True
    ledger.mark_open(held)
    # The new spread is long the 135 put that the held lot is short.
    pending = ledger.record_planned(
        nvda_put_spread(145.0, 135.0), 1, "new", TradingMode.SANDBOX
    )

    with pytest.raises(ValueError, match=rf"Lot #{held.id} holds NVDA \S+ 135P"):
        check_order_entry(ledger, pending, rt, 15_000.0)


def test_order_time_check_refuses_a_leg_another_strategy_holds_the_other_way():
    ledger = Ledger(in_memory_session())
    rt = Runtime(mode=TradingMode.SANDBOX, starting_capital=15_000.0)
    pending = ledger.record_planned(
        nvda_put_spread(135.0, 130.0), 1, "new", TradingMode.SANDBOX
    )
    expiry = pending.legs[0].expiration.strftime("%Y%m%d")
    short_elsewhere = SimpleNamespace(
        contract=SimpleNamespace(
            secType="OPT",
            symbol="NVDA",
            lastTradeDateOrContractMonth=expiry,
            right="P",
            strike=130.0,
        ),
        position=-1,
    )

    with pytest.raises(ValueError, match="another strategy on this account"):
        check_order_entry(
            ledger, pending, rt, 15_000.0, account_positions=[short_elsewhere]
        )


def test_a_roll_may_keep_its_own_legs_but_not_take_the_other_side_of_another_lot():
    ledger = Ledger(in_memory_session())
    held = ledger.record_planned(
        nvda_put_spread(135.0, 130.0), 1, "held", TradingMode.SANDBOX
    )
    rolled = ledger.record_planned(
        nvda_put_spread(150.0, 145.0), 1, "rolled", TradingMode.SANDBOX
    )
    for lot in (held, rolled):
        lot.execution_verified = True
        ledger.mark_open(lot)

    def clash(candidate):
        return account_overlap(
            ledger,
            TradingMode.SANDBOX,
            candidate.symbol,
            candidate.legs,
            own_id=rolled.id,
        )

    # Rolling down to 145/140 only touches contracts no other lot holds.
    assert clash(nvda_put_spread(145.0, 140.0)) is None
    # Reversing its own 150/145 legs is the roll's own business.
    assert clash(nvda_put_spread(145.0, 150.0)) is None
    # 140/135 would be long the 135 put that the held lot is short.
    assert f"Lot #{held.id}" in clash(nvda_put_spread(140.0, 135.0))


async def test_get_underlying_daily_return_uses_last_bar_strictly_before_today():
    ib = MagicMock()
    ib.qualifyContractsAsync = AsyncMock(return_value=[])
    ib.reqHistoricalDataAsync = AsyncMock(
        return_value=[
            SimpleNamespace(date=date(2026, 12, 3), close=63.06),
            SimpleNamespace(date=date(2026, 12, 4), close=59.90),  # today's in-progress RTH bar
        ]
    )
    ret = await get_underlying_daily_return(
        ib,
        "INTC",
        current_price=58.51,
        today_et=date(2026, 12, 4),
    )
    assert ret == pytest.approx((58.51 - 63.06) / 63.06)

