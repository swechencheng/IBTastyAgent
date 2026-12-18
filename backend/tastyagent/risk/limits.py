"""Portfolio-level risk checks applied after strategy selection / sizing.

These are the last gate before an order is placed and run on the LLM's final
choices too. Any failure blocks the new entry (existing positions are managed
by ``exits.py`` independently).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..config import RiskLimits, resolve_symbol_theme


@dataclass(frozen=True)
class PortfolioState:
    net_liq: float
    bp_used: float  # current aggregate buying power in use (dollars)
    open_positions: int
    positions_for_symbol: int  # open positions in the candidate's symbol
    realized_pnl_today: float  # signed dollars realized so far today
    consecutive_losses: int  # losing trades closed in a row
    cushion: float | None = None  # IBKR margin cushion ratio (Excess Liquidity / Net Liq)
    is_live: bool = False  # whether currently executing in live trading mode
    losing_symbols: frozenset[str] = frozenset()  # symbols with an open losing position
    spread_bp_used: float = 0.0  # BP currently allocated to defined-risk credit spreads / iron condors
    undefined_bp_used: float = 0.0  # BP currently allocated to undefined-risk strangles / naked puts
    short_put_symbols: frozenset[str] = frozenset()  # symbols with an open short-put leg
    short_call_symbols: frozenset[str] = frozenset()  # symbols with an open short-call leg
    symbol_daily_returns: dict[str, float] = field(default_factory=dict)  # intraday fractional return vs prev close
    theme_bullish_bp_used: dict[str, float] = field(default_factory=dict)  # short-put BP used per correlated theme
    portfolio_dollar_delta: float = 0.0  # signed aggregate Dollar Delta ($) across open positions


@dataclass(frozen=True)
class RiskResult:
    ok: bool
    violations: tuple[str, ...]


def check_new_entry(
    symbol: str,
    incremental_bp: float,
    state: PortfolioState,
    limits: RiskLimits,
    *,
    is_defined_risk: bool | None = None,
    has_short_put: bool = False,
    has_short_call: bool = False,
    incremental_dollar_delta: float = 0.0,
    daily_return: float | None = None,
) -> RiskResult:
    """Decide whether a new entry consuming ``incremental_bp`` is permitted."""
    v: list[str] = []

    if limits.kill_switch:
        v.append("kill switch engaged")

    if state.is_live and state.cushion is not None and state.cushion < limits.min_cushion_pct:
        v.append(
            f"IBKR account cushion {state.cushion:.1%} < min {limits.min_cushion_pct:.0%}"
        )

    # Tom Sosnoff: Don't average down on losing trades
    if limits.anti_averaging_down and symbol in state.losing_symbols:
        v.append(f"anti-averaging-down: {symbol} has an open losing position")

    # Directional short-side dedup: max 1 short-put and 1 short-call exposure per underlying
    if limits.no_same_side_overlap:
        if has_short_put and symbol in state.short_put_symbols:
            v.append(
                f"directional overlap: {symbol} already has an open short-put position"
            )
        if has_short_call and symbol in state.short_call_symbols:
            v.append(
                f"directional overlap: {symbol} already has an open short-call position"
            )

    # Falling-knife guard: block short-put entries when underlying drops <= -threshold today
    sym_ret = (
        daily_return
        if daily_return is not None
        else state.symbol_daily_returns.get(symbol)
    )
    if (
        limits.max_underlying_daily_drop_pct > 0
        and has_short_put
        and sym_ret is not None
        and sym_ret <= -limits.max_underlying_daily_drop_pct
    ):
        v.append(
            f"falling-knife guard: {symbol} daily return {sym_ret:+.1%} <= "
            f"-{limits.max_underlying_daily_drop_pct:.1%} blocks short-put entry"
        )

    if state.open_positions >= limits.max_positions:
        v.append(f"open positions {state.open_positions} >= max {limits.max_positions}")

    if state.positions_for_symbol >= limits.max_positions_per_symbol:
        v.append(
            f"{symbol} positions {state.positions_for_symbol} >= max "
            f"{limits.max_positions_per_symbol}"
        )

    if state.net_liq > 0:
        projected_bp_pct = (state.bp_used + incremental_bp) / state.net_liq
        if projected_bp_pct > limits.max_total_bp_pct:
            v.append(
                f"projected BP {projected_bp_pct:.0%} > max {limits.max_total_bp_pct:.0%}"
            )

        # Strategy-specific allocation limits (Tastytrade portfolio buckets)
        if is_defined_risk is True:
            spread_bp_pct = (state.spread_bp_used + incremental_bp) / state.net_liq
            if spread_bp_pct > limits.max_spread_bp_pct:
                v.append(
                    f"projected spread BP {spread_bp_pct:.0%} > max {limits.max_spread_bp_pct:.0%}"
                )
        elif is_defined_risk is False:
            undef_bp_pct = (state.undefined_bp_used + incremental_bp) / state.net_liq
            if undef_bp_pct > limits.max_undefined_bp_pct:
                v.append(
                    f"projected undefined-risk BP {undef_bp_pct:.0%} > max {limits.max_undefined_bp_pct:.0%}"
                )

        # Correlated theme short-put BP concentration limit
        if limits.max_theme_bullish_bp_pct > 0 and has_short_put:
            theme = resolve_symbol_theme(symbol, limits.custom_theme_groups)
            if theme is not None:
                used_theme_bp = state.theme_bullish_bp_used.get(theme, 0.0)
                proj_theme_pct = (used_theme_bp + incremental_bp) / state.net_liq
                if proj_theme_pct > limits.max_theme_bullish_bp_pct:
                    v.append(
                        f"theme concentration: {theme} short-put BP {proj_theme_pct:.1%} > "
                        f"max {limits.max_theme_bullish_bp_pct:.0%}"
                    )

        # Portfolio net positive Dollar Delta cap (only gates delta-increasing entries so bearish hedges remain allowed)
        if limits.max_portfolio_long_delta_pct > 0 and incremental_dollar_delta > 0:
            proj_long_delta_pct = (
                state.portfolio_dollar_delta + incremental_dollar_delta
            ) / state.net_liq
            if proj_long_delta_pct > limits.max_portfolio_long_delta_pct:
                v.append(
                    f"portfolio long delta {proj_long_delta_pct:.1%} > "
                    f"max {limits.max_portfolio_long_delta_pct:.0%}"
                )

        daily_loss_pct = -state.realized_pnl_today / state.net_liq
        if daily_loss_pct >= limits.max_daily_loss_pct:
            v.append(
                f"daily loss {daily_loss_pct:.1%} >= max {limits.max_daily_loss_pct:.1%}"
            )

    if state.consecutive_losses >= limits.consecutive_loss_halt:
        v.append(
            f"{state.consecutive_losses} consecutive losses >= halt "
            f"{limits.consecutive_loss_halt}"
        )

    return RiskResult(ok=not v, violations=tuple(v))
