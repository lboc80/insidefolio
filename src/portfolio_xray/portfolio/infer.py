"""Fill in what the configuration leaves out, from the portfolio file alone.

With no YAML (or a partial one) every fund of the export that the
configuration does not describe gets an :class:`InstrumentConfig` inferred
here, and every bond a :class:`BondConfig`, so ``analyze portfolio.csv`` runs without any setup:

* ``ticker``: the configured one, else the OpenFIGI listing (a position that
  cannot be priced is left out, with a warning);
* ``security_type``: what OpenFIGI says the instrument is. A single stock
  (common, preferred, ADR, REIT) also gets its other listings as
  ``ticker_alternatives`` and none of the fund traits below: no fund facts,
  no proxy, not cash-like;
* ``label``: the name in the export;
* ``cash_like``: a money-market name (``overnight``, ``money market``…) or
  investment focus in the fund facts, when a ``facts`` lookup is given;
* ``asset_class``: from the same investment focus, so that bond and commodity
  funds stay out of the equity look-through;
* ``focus``: the investment focus itself (``Bonds, USD, World``), from which
  the currency of a bond or money-market fund is read;
* ``name``: the official fund name in the fund facts, from which a currency
  hedge is read when the broker abbreviates it;
* ``bounds``: the current weight in the fund sleeve ± ``model.bounds_delta``;
* ``proxy``: for a fund launched less than ``model.min_months_direct`` months
  ago, a long-history ETF on its index or market, when the fund facts allow
  one (see :mod:`portfolio_xray.instruments.proxies`);
* everything else (currency exposure, look-through sources) stays unset and
  falls back to the engine defaults: the currency exposure of a fund is then
  deduced when the analysis runs (see ``pipeline._currency_map``).

A line without a ticker is taken for a bond when OpenFIGI describes it with a
coupon and a maturity (see :mod:`portfolio_xray.instruments.bonds`) or its name
says so. Its terms come from the ``listed`` lookup (Borsa Italiana) when it
knows the bond, else from OpenFIGI's description. A bond whose terms cannot be
established is left out with a warning, and one whose terms are not the whole
story (rising coupons, inflation, resets, another currency) is modelled with a
warning. Every decision is written to the diagnostics.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date
from typing import Literal

from portfolio_xray.config.models import (
    STOCK_SECURITY_TYPES,
    AppConfig,
    BondConfig,
    InstrumentConfig,
)
from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.instruments.bonds import (
    ListedBond,
    btp_query,
    infer_bond,
    infer_listed_bond,
    parse_description,
)
from portfolio_xray.instruments.proxies import ProxyChoice, proxy_for
from portfolio_xray.instruments.resolver import IsinResolver
from portfolio_xray.lookthrough.issuers.etfcompare import FundFacts
from portfolio_xray.portfolio.schema import Portfolio, Position

__all__ = [
    "BOND_NOTES",
    "asset_class_of",
    "complete_config",
    "is_bond_like",
    "is_cash_like",
    "position_size",
    "with_listing",
]

#: Diagnostics about bonds modelled only approximately.
BOND_NOTES = (
    "bond_step_up_approximate",
    "bond_rate_may_change",
    "bond_inflation_approximate",
    "bond_variable_approximate",
    "bond_foreign_currency",
    "bond_valued_at_cost",
    "bond_ytm_unavailable",
)

_BOND_NAME = re.compile(
    r"\b(BTP|BOT|CCT|CTZ|BUND|BUNDESANLEIHE|OAT|GILT|TREASURY|OBBLIGAZ\w*|GOVT)\b", re.I
)
_CASH_NAME = re.compile(
    r"\b(OVERNIGHT|MONEY\s+MARKET|MONETARIO|LIQUIDITY|ULTRA\s*SHORT|ESTR|€STR|EONIA)\b", re.I
)

AssetClass = Literal["equity", "bond", "commodity", "other"]
#: First part of the investment focus in the fund facts -> asset class.
_ASSET_CLASSES: dict[str, AssetClass] = {
    "equity": "equity",
    "real estate": "equity",
    "bonds": "bond",
    "commodities": "commodity",
    "precious metals": "commodity",
    "cryptocurrencies": "other",
}


def is_bond_like(name: str) -> bool:
    """The export name says government/corporate bond rather than fund."""
    return _BOND_NAME.search(name) is not None


def is_cash_like(name: str) -> bool:
    """The fund name says money market / overnight rate."""
    return _CASH_NAME.search(name) is not None


def asset_class_of(focus: str) -> AssetClass | None:
    """The asset class an investment focus such as ``Bonds, EUR, World`` starts
    with; ``None`` when it does not say."""
    return _ASSET_CLASSES.get(focus.split(",")[0].strip().lower())


def position_size(p: Position, total: float) -> dict[str, str]:
    """How much a line weighs in the portfolio, ready for a diagnostic."""
    return {"value": f"{p.value:,.0f}", "share": f"{p.value / total if total > 0 else 0.0:.1%}"}


def with_listing(
    existing: InstrumentConfig, isin: str, ticker: str, resolver: IsinResolver
) -> InstrumentConfig:
    """``existing`` with the resolved ticker, and the type and other listings
    it does not configure itself."""
    update: dict[str, object] = {"ticker": ticker}
    if existing.security_type is None and (kind := resolver.security_types.get(isin)) is not None:
        update["security_type"] = kind
    if not existing.ticker_alternatives and (others := resolver.alternatives.get(isin)):
        update["ticker_alternatives"] = others
    return existing.model_copy(update=update)


def complete_config(
    config: AppConfig,
    portfolio: Portfolio,
    resolver: IsinResolver,
    diagnostics: Diagnostics,
    facts: Callable[[str], FundFacts | None] | None = None,
    listed: Callable[[str], ListedBond | None] | None = None,
) -> AppConfig:
    """``config`` plus an inferred entry for every fund and bond it does not describe.

    Returns ``config`` itself when nothing had to be inferred.
    """
    instruments = dict(config.instruments)
    as_of = portfolio.extraction_date.date() if portfolio.extraction_date else date.today()
    new_bonds: list[BondConfig] = []
    skipped = False
    candidates = [p for p in portfolio.positions if p.isin not in config.bond_isins]

    wanted = [
        p.isin
        for p in candidates
        if p.isin not in instruments or instruments[p.isin].ticker is None
    ]
    tickers = resolver.resolve_many(wanted) if wanted else {}

    inferred: list[Position] = []
    cash_by_facts: set[str] = set()
    for p in candidates:
        existing = instruments.get(p.isin)
        if existing is not None and existing.ticker is not None:
            continue
        ticker = tickers.get(p.isin)
        if ticker is None:
            if existing is None and (p.isin in resolver.bonds or is_bond_like(p.name)):
                bond = _bond(p, portfolio.total_value, resolver, as_of, diagnostics, listed)
                if bond is None:
                    skipped = True
                else:
                    new_bonds.append(bond)
                continue
            if existing is None:
                size = position_size(p, portfolio.total_value)
                diagnostics.warn(
                    "instrument_unresolved",
                    f"{p.isin} ({p.name}), EUR {size['value']} ({size['share']} of the"
                    " portfolio): no price ticker found, so it is left out; add it under"
                    " `instruments:` with a `ticker:`",
                    isin=p.isin,
                    name=p.name,
                    **size,
                )
                skipped = True
            continue
        security_type = resolver.security_types.get(p.isin)
        others = resolver.alternatives.get(p.isin, [])
        seen = resolver.unknown_types.get(p.isin)
        if seen and (existing is None or existing.security_type is None):
            diagnostics.warn(
                "security_type_unknown",
                f"{p.name} ({p.isin}): OpenFIGI calls it {', '.join(seen)}, not one known type"
                " (fund, common stock, preferred, ADR, REIT), so it is treated as a fund. If it"
                " is a single stock, set `security_type:` under `instruments:` (common_stock,"
                " preferred, adr or reit).",
                isin=p.isin,
                name=p.name,
                ticker=ticker,
                types=list(seen),
            )
        if existing is not None:
            instruments[p.isin] = with_listing(existing, p.isin, ticker, resolver)
            diagnostics.info(
                "ticker_resolved", f"{p.isin}: ticker {ticker} (OpenFIGI)", isin=p.isin
            )
            if existing.bounds is None:
                inferred.append(p)
        elif security_type in STOCK_SECURITY_TYPES:
            instruments[p.isin] = InstrumentConfig(
                ticker=ticker,
                ticker_alternatives=others,
                label=p.name,
                security_type=security_type,
            )
            inferred.append(p)
        else:
            known = facts(p.isin) if facts is not None else None
            by_name = is_cash_like(p.name)
            by_facts = not by_name and known is not None and is_cash_like(known.focus)
            choice = None
            if not (by_name or by_facts):
                choice = proxy_for(known, as_of, config.model.min_months_direct)
            instruments[p.isin] = InstrumentConfig(
                ticker=ticker,
                label=p.name,
                cash_like=by_name or by_facts,
                asset_class=None if known is None else asset_class_of(known.focus),
                focus=known.focus if known is not None and known.focus else None,
                name=known.name if known is not None and known.name else None,
                proxy=None if choice is None else choice.proxy,
                proxy_fallback=None if choice is None else choice.fallback,
                security_type=security_type,
            )
            if by_facts:
                cash_by_facts.add(p.isin)
            if choice is not None:
                _note_proxy(p, choice, diagnostics)
            inferred.append(p)

    if inferred:
        sleeve = {p.isin: p.value for p in portfolio.positions if p.isin in instruments}
        total = sum(sleeve.values())
        delta = config.model.bounds_delta
        for p in inferred:
            weight = sleeve[p.isin] / total if total > 0 else 0.0
            bounds = (max(0.0, weight - delta), min(1.0, weight + delta))
            current = instruments[p.isin]
            instruments[p.isin] = current.model_copy(update={"bounds": bounds})
            traits = []
            if current.is_stock:
                traits.append("single stock")
            if current.cash_like:
                traits.append(
                    "cash-like by fund facts" if p.isin in cash_by_facts else "cash-like by name"
                )
            diagnostics.info(
                "instrument_inferred",
                f"{p.isin} ({p.name}): ticker {current.ticker}, "
                f"bounds {bounds[0]:.1%}-{bounds[1]:.1%} around the current weight"
                + (f", {', '.join(traits)}" if traits else ""),
                isin=p.isin,
            )

    changes: dict[str, object] = {}
    if instruments != config.instruments:
        changes["instruments"] = instruments
    if new_bonds:
        changes["bonds"] = [*config.bonds, *new_bonds]
    if skipped and not config.instruments:
        changes["portfolio"] = config.portfolio.model_copy(update={"unknown_isin": "warn"})
    return config.model_copy(update=changes) if changes else config


def _note_proxy(p: Position, choice: ProxyChoice, diagnostics: Diagnostics) -> None:
    """Say which history stands in for a young fund's, and how close it is."""
    context = {
        "isin": p.isin,
        "name": p.name,
        "months": choice.months,
        "proxy": choice.proxy,
        "matched": choice.matched,
    }
    if choice.basis == "index":
        diagnostics.warn(
            "proxy_by_index",
            f"{p.name} ({p.isin}) was launched {choice.months} months ago: before its first"
            f" price its history is that of {choice.proxy}, a fund on the same index or a very"
            f" close one ({choice.matched})",
            **context,
        )
    else:
        diagnostics.warn(
            "proxy_by_focus",
            f"{p.name} ({p.isin}) was launched {choice.months} months ago: before its first"
            f" price its history is that of {choice.proxy}, a broad fund of the same market"
            f" ({choice.matched}), not of its own index; an approximation",
            **context,
        )


def _bond(
    p: Position,
    total: float,
    resolver: IsinResolver,
    as_of: date,
    diagnostics: Diagnostics,
    listed: Callable[[str], ListedBond | None] | None,
) -> BondConfig | None:
    """The inferred entry for a bond line, with a note on what it approximates."""
    terms = None if listed is None else listed(p.isin)
    text = resolver.bonds.get(p.isin)
    if text is None and terms is None and (query := btp_query(p.name)) is not None:
        found = resolver.search_government_bonds(query.issuer, query.first, query.last)
        text = query.pick(found, as_of)
        if text is not None:
            resolver.remember_bond(p.isin, text)
    description = None if text is None else parse_description(text, as_of)
    if terms is not None:
        source, bond = "Borsa Italiana", infer_listed_bond(p, terms)
    else:
        source = "OpenFIGI"
        bond = None if description is None else infer_bond(p, description)
    if bond is None:
        size = position_size(p, total)
        diagnostics.warn(
            "bond_not_configured",
            f"{p.isin} ({p.name}), EUR {size['value']} ({size['share']} of the portfolio), looks"
            " like a bond but its terms could not be established, so it is left out; describe"
            " it under `bonds:` to include it",
            isin=p.isin,
            name=p.name,
            **size,
        )
        return None

    context = {"isin": p.isin, "name": p.name, "coupon": f"{bond.coupon_pct:g}"}
    diagnostics.info(
        "bond_inferred",
        f"{p.isin} ({p.name}): bond, coupon {context['coupon']}%, maturity {bond.maturity},"
        f" nominal {bond.nominal:,.0f} ({source})",
        maturity=bond.maturity.isoformat(),
        nominal=f"{bond.nominal:,.0f}",
        **context,
    )
    # both sources are asked what they know: a listing may not say a rate steps
    # up, and OpenFIGI's tags may
    tags = description.tags if description is not None else frozenset()
    variable = (description is not None and description.variable) or (
        terms is not None and terms.variable
    )
    if terms is not None and not variable and (terms.changing or "VALR" in tags):
        diagnostics.warn(
            "bond_rate_may_change",
            f"{p.isin} ({p.name}): the rate is not the same for the whole life; modelled at"
            f" today's, {context['coupon']}%, without later changes or premiums",
            **context,
        )
    elif terms is None and "VALR" in tags:
        diagnostics.warn(
            "bond_step_up_approximate",
            f"{p.isin} ({p.name}): the coupon rises over time; modelled at the first rate,"
            f" {context['coupon']}%, without the loyalty premium, so its yield is understated",
            **context,
        )
    if "ICPI" in tags or (terms is not None and terms.inflation):
        diagnostics.warn(
            "bond_inflation_approximate",
            f"{p.isin} ({p.name}): inflation-linked; modelled on its real coupon,"
            f" {context['coupon']}%, without inflation",
            **context,
        )
    if variable:
        diagnostics.warn(
            "bond_variable_approximate",
            f"{p.isin} ({p.name}): variable rate; modelled at {context['coupon']}% until maturity",
            **context,
        )
    if p.currency != "EUR":
        diagnostics.warn(
            "bond_foreign_currency",
            f"{p.isin} ({p.name}): issued in {p.currency}; its currency risk is not counted",
            currency=p.currency,
            **context,
        )
    return bond
