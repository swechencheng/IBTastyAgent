"""Order-time entry checks against this strategy's current account ledger."""

from collections import Counter, defaultdict
from dataclasses import dataclass

from sqlalchemy import select

from ..config import RiskLimits, resolve_symbol_theme
from ..db.models import Trade, TradeStatus
from ..models import (
    Strategy,
    short_sides_from_legs_or_strategy,
    trade_dollar_delta,
)
from ..strategy.sizing import effective_buying_power
from .contract_overlap import overlap_violation
from .limits import PortfolioState, check_new_entry
from .session import account_modes, session_losses, unverified_symbols


@dataclass(frozen=True)
class AccountExposure:
    counts: Counter[str]
    losing_symbols: set[str]
    spread_bp_used: float
    undefined_bp_used: float
    short_put_symbols: set[str]
    short_call_symbols: set[str]
    theme_bullish_bp_used: dict[str, float]
    portfolio_dollar_delta: float


def detailed_account_exposure(
    ledger,
    mode,
    params,
    limits: RiskLimits | None = None,
    *,
    exclude_id=None,
    spot_prices: dict[str, float] | None = None,
) -> AccountExposure:
    stmt = select(Trade).where(
        Trade.mode.in_(account_modes(mode)),
        Trade.status.in_((TradeStatus.OPEN, TradeStatus.WORKING)),
    )
    if exclude_id is not None:
        stmt = stmt.where(Trade.id != exclude_id)
    positions = list(ledger.s.scalars(stmt))
    spread = undefined = 0.0
    short_put_syms: set[str] = set()
    short_call_syms: set[str] = set()
    theme_bp: dict[str, float] = defaultdict(float)
    total_dollar_delta = 0.0
    custom_themes = limits.custom_theme_groups if limits is not None else ""

    for trade in positions:
        bp = effective_buying_power(trade, params)
        strat = Strategy(trade.strategy)
        if strat.is_defined_risk:
            spread += bp
        else:
            undefined += bp
        has_sp, has_sc = short_sides_from_legs_or_strategy(strat, trade.legs)
        if has_sp:
            short_put_syms.add(trade.symbol)
            theme = resolve_symbol_theme(trade.symbol, custom_themes)
            if theme is not None:
                theme_bp[theme] += bp
        if has_sc:
            short_call_syms.add(trade.symbol)
        spot = spot_prices.get(trade.symbol) if spot_prices else None
        total_dollar_delta += trade_dollar_delta(trade, spot)

    counts = Counter(t.symbol for t in positions)
    losing = {t.symbol for t in positions if t.unrealized_pnl < 0}
    return AccountExposure(
        counts=counts,
        losing_symbols=losing,
        spread_bp_used=spread,
        undefined_bp_used=undefined,
        short_put_symbols=short_put_syms,
        short_call_symbols=short_call_syms,
        theme_bullish_bp_used=dict(theme_bp),
        portfolio_dollar_delta=round(total_dollar_delta, 2),
    )


def account_exposure(ledger, mode, params, *, exclude_id=None):
    exp = detailed_account_exposure(
        ledger, mode, params, exclude_id=exclude_id
    )
    return exp.counts, exp.losing_symbols, exp.spread_bp_used, exp.undefined_bp_used


def account_overlap(
    ledger, mode, symbol, legs, *, own_id=None, account_positions=None
) -> str | None:
    """Why these legs clash with what the account already holds, if they do.

    ``own_id`` names the lot the legs belong to or replace.
    """
    modes = account_modes(mode)
    return overlap_violation(
        symbol,
        legs,
        [lot for lot in ledger.open_trades() if lot.mode in modes],
        own_id=own_id,
        positions=account_positions,
    )


def check_order_entry(
    ledger,
    trade,
    runtime,
    capital,
    cushion=None,
    *,
    spot_prices: dict[str, float] | None = None,
    symbol_daily_returns: dict[str, float] | None = None,
    account_positions=None,
):
    """Recheck after candidate selection, including after waiting for approval.

    ``account_positions`` are the broker account's net positions. Other strategies
    trade the same account, so they are only used to keep this entry off contracts
    that someone else holds the other way, never as this strategy's own holdings.
    """
    mode = runtime.mode
    if trade.mode not in account_modes(mode):
        raise ValueError("Pending trade belongs to a different trading environment")
    if capital <= 0:
        raise ValueError("No working capital available")
    limits = runtime.risk_limits()
    losses = session_losses(ledger.s, mode, capital, limits)
    if losses.halt_reason:
        raise ValueError(losses.halt_reason)
    if trade.symbol in unverified_symbols(ledger.s, mode):
        raise ValueError(f"{trade.symbol} has an unverified historical execution")
    clash = account_overlap(
        ledger,
        mode,
        trade.symbol,
        trade.legs,
        own_id=trade.id,
        account_positions=account_positions,
    )
    if clash:
        raise ValueError(clash)
    exp = detailed_account_exposure(
        ledger,
        mode,
        runtime.strategy,
        limits,
        exclude_id=trade.id,
        spot_prices=spot_prices,
    )
    reserved = effective_buying_power(trade, runtime.strategy)
    if reserved > capital * limits.max_trade_bp_pct:
        raise ValueError("Entry exceeds single-trade buying-power limit")
    strat = Strategy(trade.strategy)
    has_sp, has_sc = short_sides_from_legs_or_strategy(strat, trade.legs)
    inc_dd = trade_dollar_delta(
        trade, spot_prices.get(trade.symbol) if spot_prices else None
    )
    state = PortfolioState(
        net_liq=capital,
        bp_used=exp.spread_bp_used + exp.undefined_bp_used,
        open_positions=sum(exp.counts.values()),
        positions_for_symbol=exp.counts[trade.symbol],
        realized_pnl_today=losses.realized,
        consecutive_losses=losses.streak,
        cushion=cushion,
        is_live=mode.is_live,
        losing_symbols=frozenset(exp.losing_symbols),
        spread_bp_used=exp.spread_bp_used,
        undefined_bp_used=exp.undefined_bp_used,
        short_put_symbols=frozenset(exp.short_put_symbols),
        short_call_symbols=frozenset(exp.short_call_symbols),
        symbol_daily_returns=dict(symbol_daily_returns or {}),
        theme_bullish_bp_used=dict(exp.theme_bullish_bp_used),
        portfolio_dollar_delta=exp.portfolio_dollar_delta,
    )
    verdict = check_new_entry(
        trade.symbol,
        reserved,
        state,
        limits,
        is_defined_risk=strat.is_defined_risk,
        has_short_put=has_sp,
        has_short_call=has_sc,
        incremental_dollar_delta=inc_dd,
    )
    if not verdict.ok:
        raise ValueError("; ".join(verdict.violations))
