"""Portfolio-level aggregations that need the configuration.

These functions are the bridge between an imported
:class:`~portfolio_xray.portfolio.Portfolio` (ISIN, quantity, value) and
the analyses (which sleeve an instrument belongs to, its weight, its bounds,
its marked-to-market value). They are pure: no printing, no network.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from portfolio_xray.config.models import AppConfig
from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.portfolio.schema import InstrumentType, Portfolio, Position

__all__ = [
    "MARKET_PRICE_TOLERANCE",
    "UnknownInstrumentError",
    "bond_values",
    "classify",
    "derive_bounds",
    "feasible",
    "fund_values",
    "fund_weights",
    "mark_to_market",
]

MARKET_PRICE_TOLERANCE = 0.15
"""A market price further than this from the broker price is distrusted
(other listing, other scale) and the position keeps the value in the file."""


class UnknownInstrumentError(ValueError):
    """The export contains ISINs the configuration does not describe."""

    def __init__(self, positions: tuple[Position, ...]) -> None:
        self.positions = positions
        lines = "\n".join(f"      {p.isin}  {p.name}  (EUR {p.value:,.2f})" for p in positions)
        super().__init__(
            "ISINs in the portfolio without a configuration entry (instruments or bonds):\n"
            + lines
            + "\n  Add them to the configuration (ticker, bounds, proxy, currencies)."
        )


def classify(
    portfolio: Portfolio, config: AppConfig, diagnostics: Diagnostics | None = None
) -> Portfolio:
    """Assign instrument types from the configuration.

    Funds are ISINs under ``instruments:`` (single stocks, by their
    ``security_type``, are stocks), bonds under ``bonds:``; anything
    else stays ``UNKNOWN`` — an error by default (``portfolio.unknown_isin``),
    or a warning when the configuration says so.
    """
    diagnostics = Diagnostics() if diagnostics is None else diagnostics
    typed: list[Position] = []
    for p in portfolio.positions:
        if p.isin in config.instruments:
            stock = config.instruments[p.isin].is_stock
            typed.append(p.with_type(InstrumentType.STOCK if stock else InstrumentType.FUND))
        elif p.isin in config.bond_isins:
            typed.append(p.with_type(InstrumentType.BOND))
        else:
            typed.append(p.with_type(InstrumentType.UNKNOWN))
    out = portfolio.model_copy(update={"positions": tuple(typed)})
    unknown = out.unknown
    if unknown:
        if config.portfolio.unknown_isin == "error":
            raise UnknownInstrumentError(unknown)
        diagnostics.warn(
            "unknown_instruments",
            "positions without configuration are excluded; weights are distorted: "
            + ", ".join(f"{p.isin} ({p.name})" for p in unknown),
            isins=[p.isin for p in unknown],
        )
    residual = out.cash
    if abs(residual) > 0.005 * out.total_value:
        diagnostics.info(
            "cash_residual",
            f"declared total differs from positions by EUR {residual:,.2f}"
            " (cash or excluded instruments)",
            amount=residual,
        )
    elif abs(residual) >= 0.01:
        diagnostics.info("implicit_cash", f"implicit cash EUR {residual:,.2f}", amount=residual)
    return out


def fund_values(portfolio: Portfolio) -> dict[str, float]:
    """ISIN → value of the fund sleeve, in export order."""
    return {p.isin: p.value for p in portfolio.funds}


def bond_values(portfolio: Portfolio) -> dict[str, float]:
    return {p.isin: p.value for p in portfolio.bonds}


def fund_weights(values: Mapping[str, float]) -> dict[str, float]:
    total = sum(values.values())
    if total <= 0:
        return dict.fromkeys(values, 0.0)
    return {k: v / total for k, v in values.items()}


def derive_bounds(
    values: Mapping[str, float], config: AppConfig, mode: str | None = None
) -> dict[str, tuple[float, float]]:
    """Optimiser bounds per ISIN according to ``model.bounds_mode``.

    ``fixed`` uses the configured bounds; the other modes derive them from the
    current weights. With
    ``model.money_market_fixed_weight`` a ``cash_like`` instrument is held at
    its current weight in every mode (v4.10).
    """
    mode = mode or config.model.bounds_mode
    delta = config.model.bounds_delta
    weights = fund_weights(values)
    pinned = {
        isin: (weights[isin], weights[isin])
        for isin in values
        if config.model.money_market_fixed_weight and config.instruments[isin].cash_like
    }
    if mode == "fixed":
        out: dict[str, tuple[float, float]] = {}
        for isin in values:
            bounds = pinned.get(isin, config.instruments[isin].bounds)
            if bounds is None:
                raise ValueError(f"{isin}: no bounds configured")
            out[isin] = bounds
        return out
    out = {}
    for isin, w in weights.items():
        if mode == "weight_pm_5":
            lo, hi = w - 0.05, w + 0.05
        elif mode == "weight_pm_30":
            lo, hi = w - 0.30, w + 0.30
        elif mode == "weight_pm":
            lo, hi = w - delta, w + delta
        elif mode == "weight_rel_30":
            lo, hi = w * 0.70, w * 1.30
        else:
            raise ValueError(f"unknown bounds mode {mode!r}")
        out[isin] = pinned.get(isin, (max(0.0, lo), min(1.0, hi)))
    return out


def feasible(bounds: Iterable[tuple[float, float]]) -> bool:
    """Whether some allocation of 100 % satisfies ``bounds``."""
    pairs = list(bounds)
    return sum(lo for lo, _ in pairs) <= 1.0 + 1e-9 and sum(hi for _, hi in pairs) >= 1.0 - 1e-9


def mark_to_market(
    portfolio: Portfolio,
    last_prices: Mapping[str, float | None],
    diagnostics: Diagnostics | None = None,
    price_sources: Mapping[str, str] | None = None,
) -> dict[str, float]:
    """Current value of each fund position from the latest market price.

    The broker price is the reference (``value / quantity`` for a line in
    another currency than the euro, whose price the file gives in that
    currency): a missing or non-positive market price,
    or one further than :data:`MARKET_PRICE_TOLERANCE` from it (another
    listing, another scale), leaves the position at ``value``, the amount every
    other analysis uses, rather than at a quantity times a rounded price (used
    only for a line without a value). Values are rounded to cents.
    """
    diagnostics = Diagnostics() if diagnostics is None else diagnostics
    price_sources = price_sources or {}
    out: dict[str, float] = {}
    for p in portfolio.funds:
        implied = p.value / p.quantity if p.quantity else 0.0
        # the file's price is in the line's currency, its value in euro: a line
        # quoted in another currency is compared through its value
        broker_price = (p.price or implied) if p.currency == "EUR" else implied
        market = last_prices.get(p.isin)
        source = price_sources.get(p.isin, "market")
        kept = p.value if p.value > 0 else p.quantity * broker_price
        if market is None or market <= 0:
            diagnostics.warn(
                "market_price_missing",
                f"{p.isin}: market price not available, value kept at EUR {kept:,.2f}",
                isin=p.isin,
            )
            value = kept
        elif broker_price > 0 and abs(market / broker_price - 1) > MARKET_PRICE_TOLERANCE:
            diagnostics.warn(
                "market_price_distrusted",
                f"{p.isin}: {source} {market:.4f} vs broker {broker_price:.4f}"
                f" (>{MARKET_PRICE_TOLERANCE:.0%}), value kept at EUR {kept:,.2f}",
                isin=p.isin,
                market=market,
                broker=broker_price,
            )
            value = kept
        else:
            value = p.quantity * float(market)
        out[p.isin] = round(value, 2)
    return out
