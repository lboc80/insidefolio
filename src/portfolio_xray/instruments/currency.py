"""Currencies of a fund: the one it is quoted in, and the one it is exposed to.

The quote currency is derived from the Yahoo exchange suffix (table in
:mod:`portfolio_xray.instruments.exchanges`); single tickers can be
overridden with ``sources.ticker_currency_overrides`` in the configuration.

The exposure of a fund that is not an equity fund cannot be read from the
countries of its holdings, and its quote currency says nothing about it (a
gold ETC quoted in euro is still gold, priced in dollars).
:func:`fund_currency` reads it from what the fund says of itself.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from portfolio_xray.instruments import exchanges

__all__ = ["FundCurrency", "fund_currency", "quote_currency"]

_CODES = "EUR|USD|GBP|CHF|JPY|CAD|AUD|SEK|NOK|DKK"
#: "EUR Hedged", "EUR-Hedged", "EUR Hdg", "Hedged EUR", "hedged to EUR"
_HEDGED = re.compile(
    rf"\b(?P<before>{_CODES})[\s-]*(?:HEDGED|HDG)\b|\b(?:HEDGED|HDG)\s+(?:TO\s+)?(?P<after>{_CODES})\b",
    re.I,
)
_FOCUS_WITH_CURRENCY = ("bonds", "money market")
_CURRENCY_CODE = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True)
class FundCurrency:
    """The currency a fund is exposed to, and how it was found."""

    currency: str
    basis: Literal["hedged", "focus", "commodity"]


def quote_currency(ticker: str, overrides: Mapping[str, str] | None = None) -> str:
    """Currency in which ``ticker`` is quoted.

    An override for the exact ticker wins; otherwise the exchange suffix
    decides (no suffix and ``.L`` → USD, ``.MI``/``.DE``/``.PA``/``.AS``/``.F``
    → EUR, ``.SW`` → CHF, unknown suffix → EUR).
    """
    if overrides and ticker in overrides:
        return overrides[ticker]
    return exchanges.suffix_currency(ticker)


def fund_currency(
    names: tuple[str, ...],
    focus: str | None,
    asset_class: str | None,
    cash_like: bool = False,
) -> FundCurrency | None:
    """The currency exposure of a fund, from its own description.

    In this order: a currency hedge in any of ``names`` ("EUR Hedged" and
    the like), for any fund; for a bond or money-market fund, the currency of
    its investment ``focus`` (``Bonds, USD, World`` → USD); for a commodity
    fund, the dollar its commodities are priced in. ``None`` when none of
    these says, e.g. an equity fund, or a bond fund whose focus names no
    currency (``Bonds, World``).
    """
    for name in names:
        match = _HEDGED.search(name)
        if match is not None:
            return FundCurrency((match["before"] or match["after"]).upper(), "hedged")
    parts = [p.strip() for p in (focus or "").split(",")]
    kind = parts[0].lower()
    if asset_class == "bond" or cash_like or kind in _FOCUS_WITH_CURRENCY:
        for part in parts[1:]:
            if _CURRENCY_CODE.match(part):
                return FundCurrency(part, "focus")
        return None
    if asset_class == "commodity":
        return FundCurrency("USD", "commodity")
    return None
