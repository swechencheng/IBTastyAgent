"""Configuration: trading mode, strategy parameters, and risk limits.

All tunable thresholds live here so the *rules* stay fixed while their *parameters*
can adapt and be backtested. This module is intentionally stdlib-only so the
safety-critical strategy/risk core is importable and testable without any
third-party dependencies. Environment/.env loading lives in ``settings.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from math import isfinite


class TradingMode(str, Enum):
    """Lifecycle stages. Promotion between them is manual and recorded."""

    BACKTEST = "backtest"
    SANDBOX = "sandbox"
    LIVE_APPROVAL = "live_approval"  # one-click approval required per order
    LIVE_AUTO = "live_auto"  # opt-in autonomous live trading

    @property
    def is_live(self) -> bool:
        return self in (TradingMode.LIVE_APPROVAL, TradingMode.LIVE_AUTO)

    @property
    def requires_approval(self) -> bool:
        """Live-approval mode gates every order behind a user click."""
        return self is TradingMode.LIVE_APPROVAL

    @property
    def uses_cert_environment(self) -> bool:
        """Sandbox uses TastyTrade's cert (paper) environment."""
        return self is TradingMode.SANDBOX


@dataclass(frozen=True)
class StrategyParams:
    """Entry/exit thresholds encoding TastyTrade mechanics."""

    # --- Entry guardrails ---
    min_iv_rank: float = 0.30  # only sell premium when IV rank is elevated
    min_dte: int = 30
    max_dte: int = 55
    target_dte: int = 45
    max_short_leg_delta: float = 0.25  # abs delta cap on undefined-risk short leg (~16-25 delta)
    target_short_delta: float = 0.18  # target delta for undefined-risk short strikes (~16-20 delta)
    spread_max_short_leg_delta: float = 0.35  # abs delta cap on defined-risk spread/condor short legs
    spread_target_short_delta: float = 0.30  # ~30-delta target on defined-risk spreads for 25%-33% credit/width
    spread_long_delta: float = (
        0.07  # fallback delta for protective long wings (spreads / condors)
    )
    # Defined-risk spread / condor rule: min credit collected as ratio of strike width (Tastytrade 25%-33% rule)
    min_credit_width_ratio: float = 0.25
    # For index/ETF call credit spreads (SPX, QQQ, SPY, etc.), upside risk velocity is lower; allow 20%-25% width
    index_call_min_credit_width_ratio: float = 0.20
    prefer_monthly_expirations: bool = True
    # Liquidity filters
    max_bid_ask_width_pct: float = 0.10  # width / mid
    min_open_interest: int = 500
    min_daily_volume: int = 100
    earnings_blackout_days: int = 7  # avoid opening within N days of earnings
    enforce_min_vix: bool = True  # skip opening new positions when VIX < min_vix
    min_vix: float = 15.0  # minimum VIX level required to open new short premium positions
    max_iron_condor_entry_vix: float = 25.0  # block new iron condors above this VIX
    universe_top_n: int = 25  # scan top-N highest-IVR names so affordable ETFs are not starved

    # --- Exit / management ---
    take_profit_pct: float = 0.50  # manage winners at 50% of max profit
    manage_dte: int = 14  # roll out / manage at 14 DTE (gives recovery room vs 21 DTE)
    tested_delta_threshold: float = 0.45  # short-leg |delta| that counts as "tested"
    # Roll the untested side only when that moves its short delta at least this much closer to
    # target_short_delta. A leg already at target is left alone instead of creeping in a strike
    # per cycle for as long as the other side stays tested. Must stay below target_short_delta.
    untested_roll_min_delta_gain: float = 0.03
    use_hard_stop: bool = (
        False  # tastytrade leans on management, not stops; off by default
    )
    stop_loss_multiple: float = 2.0  # if use_hard_stop: close at N x credit loss

    def __post_init__(self):
        if self.min_vix < 0:
            raise ValueError(f"min_vix ({self.min_vix}) cannot be negative")
        if (
            not isfinite(self.max_iron_condor_entry_vix)
            or self.max_iron_condor_entry_vix < 0
        ):
            raise ValueError("max_iron_condor_entry_vix must be finite and nonnegative")
        if self.min_credit_width_ratio <= 0:
            raise ValueError(
                f"min_credit_width_ratio ({self.min_credit_width_ratio}) must be strictly positive"
            )
        if self.index_call_min_credit_width_ratio <= 0:
            raise ValueError(
                f"index_call_min_credit_width_ratio ({self.index_call_min_credit_width_ratio}) must be strictly positive"
            )
        if self.target_short_delta > self.max_short_leg_delta:
            raise ValueError(
                f"target_short_delta ({self.target_short_delta}) cannot exceed "
                f"max_short_leg_delta ({self.max_short_leg_delta})"
            )
        if self.spread_target_short_delta > self.spread_max_short_leg_delta:
            raise ValueError(
                f"spread_target_short_delta ({self.spread_target_short_delta}) cannot exceed "
                f"spread_max_short_leg_delta ({self.spread_max_short_leg_delta})"
            )
        if self.max_short_leg_delta >= self.tested_delta_threshold:
            raise ValueError(
                f"max_short_leg_delta ({self.max_short_leg_delta}) must be strictly "
                f"less than tested_delta_threshold ({self.tested_delta_threshold})"
            )
        if self.spread_max_short_leg_delta >= self.tested_delta_threshold:
            raise ValueError(
                f"spread_max_short_leg_delta ({self.spread_max_short_leg_delta}) must be strictly "
                f"less than tested_delta_threshold ({self.tested_delta_threshold})"
            )
        # No roll can gain more than the target delta itself, so a larger minimum would switch
        # the untested-side defence off without saying so.
        if (
            not isfinite(self.untested_roll_min_delta_gain)
            or not 0 < self.untested_roll_min_delta_gain < self.target_short_delta
        ):
            raise ValueError(
                f"untested_roll_min_delta_gain ({self.untested_roll_min_delta_gain}) must be "
                f"positive and less than target_short_delta ({self.target_short_delta})"
            )


DEFAULT_CORRELATED_THEMES: dict[str, frozenset[str]] = {
    "semiconductors": frozenset(
        {
            "NVDA",
            "INTC",
            "AMD",
            "AVGO",
            "TSM",
            "MU",
            "QCOM",
            "ARM",
            "MRVL",
            "ASML",
            "LRCX",
            "AMAT",
            "KLAC",
            "TXN",
            "ON",
            "NXPI",
            "SMCI",
            "SMH",
            "SOXX",
            "SOXL",
            "DRAM",
        }
    ),
    "crypto": frozenset(
        {
            "IBIT",
            "FBTC",
            "BITO",
            "ETHA",
            "COIN",
            "MSTR",
            "MARA",
            "RIOT",
            "CLSK",
            "IREN",
            "CORZ",
            "HUT",
            "BITF",
        }
    ),
    "ev_auto": frozenset({"TSLA", "RIVN", "LCID", "NIO", "LI", "XPEV", "F", "GM"}),
    "cloud_ai_software": frozenset(
        {
            "MSFT",
            "ORCL",
            "CRM",
            "NOW",
            "SNOW",
            "PLTR",
            "PANW",
            "CRWD",
            "DDOG",
            "NET",
            "MDB",
            "IGV",
            "NBIS",
            "CIBR",
            "HACK",
        }
    ),
    "mega_consumer_tech": frozenset(
        {
            "AAPL",
            "GOOGL",
            "GOOG",
            "AMZN",
            "META",
            "NFLX",
            "UBER",
            "SHOP",
            "ABNB",
            "BABA",
            "XLK",
            "XLY",
        }
    ),
    "energy": frozenset(
        {"XLE", "XOM", "CVX", "OXY", "SLB", "HAL", "COP", "EOG", "USO"}
    ),
    "financials": frozenset(
        {"XLF", "JPM", "BAC", "GS", "MS", "C", "WFC", "SCHW", "BLK", "SOFI"}
    ),
}


def parse_theme_groups(custom_theme_groups: str = "") -> dict[str, frozenset[str]]:
    """Return effective theme -> symbols mapping, overlaying optional custom spec.

    Custom spec format: ``"semiconductors:NVDA,AMD;crypto:IBIT,COIN"``.
    A symbol reassigned in ``custom_theme_groups`` is moved out of its prior default group.
    """
    groups: dict[str, set[str]] = {
        theme: set(syms) for theme, syms in DEFAULT_CORRELATED_THEMES.items()
    }
    raw = (custom_theme_groups or "").strip()
    if raw:
        for chunk in raw.split(";"):
            part = chunk.strip()
            if not part or ":" not in part:
                continue
            theme_raw, syms_raw = part.split(":", 1)
            theme = theme_raw.strip().lower()
            syms = {s.strip().upper() for s in syms_raw.split(",") if s.strip()}
            if not theme or not syms:
                continue
            for existing_syms in groups.values():
                existing_syms.difference_update(syms)
            groups.setdefault(theme, set()).update(syms)
    return {t: frozenset(s) for t, s in groups.items() if s}


def resolve_symbol_theme(symbol: str, custom_theme_groups: str = "") -> str | None:
    """Resolve the correlated theme bucket for ``symbol``, or ``None`` if ungrouped."""
    sym = (symbol or "").strip().upper()
    if not sym:
        return None
    for theme, members in parse_theme_groups(custom_theme_groups).items():
        if sym in members:
            return theme
    return None


@dataclass(frozen=True)
class RiskLimits:
    """Portfolio-level safety rails enforced after strategy selection."""

    max_trade_bp_pct: float = 0.25  # max buying-power reduction per trade vs net liq
    # ^ 25% at $10k = $2,500/trade. 5% was too tight for defined-risk spreads at this
    #   working capital (most got rejected on sizing); tune live via PUT /api/settings.
    max_total_bp_pct: float = 0.40  # max aggregate BP usage vs net liq
    # Strategy-specific allocation limits (Tastytrade portfolio balance)
    max_spread_bp_pct: float = 0.20  # max 20% of net liq in defined-risk credit spreads / iron condors
    max_undefined_bp_pct: float = 0.40  # max 40% of net liq in undefined-risk strangles / naked puts
    anti_averaging_down: bool = True  # prohibit new positions in symbols that currently hold an open losing position
    no_same_side_overlap: bool = True  # at most 1 short-put and 1 short-call exposure per underlying
    max_underlying_daily_drop_pct: float = 0.05  # block short-put entries when underlying daily drop <= -5% (0 disables)
    max_theme_bullish_bp_pct: float = 0.20  # max 20% of net liq in short-put BP within any single correlated theme
    max_portfolio_long_delta_pct: float = 0.50  # max 50% of net liq in net positive portfolio Dollar Delta
    custom_theme_groups: str = ""  # optional "theme:SYM1,SYM2;..." override
    max_positions: int = 15
    max_positions_per_symbol: int = 2
    max_daily_loss_pct: float = 0.03  # halt new entries after this daily drawdown
    consecutive_loss_halt: int = 5  # halt after N losing trades in a row
    kill_switch: bool = False  # hard stop on all new orders
    min_cushion_pct: float = 0.30  # live trading cushion guard: halt new entries if cushion < 30%

    def __post_init__(self):
        for name in (
            "max_underlying_daily_drop_pct",
            "max_theme_bullish_bp_pct",
            "max_portfolio_long_delta_pct",
        ):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not isfinite(val) or val < 0:
                raise ValueError(f"{name} ({val}) must be a finite, non-negative number")

