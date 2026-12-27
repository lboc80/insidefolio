"""Single shares for the tests: prices, exchange rates, OpenFIGI listings and
the company profile Yahoo gives (``yfinance.Ticker(...).info``).

The companies are real (the look-through keys on their names and ISINs, and
the reference funds hold some of them); prices, rates and amounts are
synthetic. :func:`add_stocks` registers them on a scenario's fakes.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from portfolio_xray.testing.fakes import FakeHttp, FakeResponse, FakeYahoo
from portfolio_xray.testing.holdings_universe import fund_constituents
from portfolio_xray.testing.synthetic import EUR_HOLIDAYS, USD_HOLIDAYS, SeriesSpec

__all__ = [
    "FX_LEVELS",
    "STOCKS",
    "Stock",
    "add_stocks",
    "etfcompare_holdings",
    "stock_listings",
]


@dataclass(frozen=True)
class Stock:
    isin: str
    name: str
    """Name in a broker export."""
    ticker: str
    """The Yahoo ticker the resolver should choose."""
    currency: str
    """The currency Yahoo declares for the listing (``GBp`` = pence)."""
    last: float
    """Last close, in ``currency``."""
    figi: tuple[dict[str, str], ...]
    """OpenFIGI listings (``exchCode``, ``ticker``, ``name``)."""
    info: dict[str, Any] = field(default_factory=dict)
    """``yfinance.Ticker(ticker).info``."""
    other_listings: dict[str, tuple[str, float]] = field(default_factory=dict)
    """Other Yahoo tickers with prices: ticker → (currency, last close)."""


def _figi(
    name: str, *listings: tuple[str, str], kind: str = "Common Stock"
) -> tuple[dict[str, str], ...]:
    return tuple(
        {
            "ticker": symbol,
            "exchCode": code,
            "name": name,
            "marketSector": "Equity",
            "securityType": kind,
            "securityType2": kind,
        }
        for code, symbol in listings
    )


STOCKS: dict[str, Stock] = {
    "apple": Stock(
        "US0378331005",
        "APPLE INC",
        "AAPL",
        "USD",
        210.0,
        # Milan first, as OpenFIGI may list it: the share must still go to the US
        _figi("APPLE INC", ("IM", "1AAPL"), ("GY", "APC"), ("US", "AAPL"), ("UW", "AAPL")),
        {
            "longName": "Apple Inc.",
            "country": "United States",
            "sector": "Technology",
            "currency": "USD",
        },
        {"1AAPL.MI": ("EUR", 180.0)},
    ),
    "berkshire": Stock(
        "US0846707026",
        "BERKSHIRE HATHAWAY INC-CL B",
        "BRK-B",
        "USD",
        480.0,
        _figi("BERKSHIRE HATHAWAY INC-CL B", ("GY", "BRYN"), ("US", "BRK/B"), ("UN", "BRK/B")),
        {
            "longName": "Berkshire Hathaway Inc.",
            "country": "United States",
            "sector": "Financial Services",
            "currency": "USD",
        },
    ),
    "eni": Stock(
        "IT0003132476",
        "ENI SPA",
        "ENI.MI",
        "EUR",
        14.0,
        # the consolidated US code is an over-the-counter quote, never chosen
        _figi("ENI SPA", ("US", "EIPAF"), ("GY", "ENI"), ("IM", "ENI")),
        {
            "longName": "Eni S.p.A.",
            "country": "Italy",
            "sector": "Energy",
            "currency": "EUR",
        },
    ),
    "nestle": Stock(
        "CH0038863350",
        "NESTLE SA-REG",
        "NESN.SW",
        "CHF",
        88.0,
        _figi("NESTLE SA-REG", ("GY", "NESR"), ("US", "NSRGF"), ("SW", "NESN")),
        {
            "longName": "Nestlé S.A.",
            "country": "Switzerland",
            "sector": "Consumer Defensive",
            "currency": "CHF",
        },
    ),
    "bp": Stock(
        "GB0007980591",
        "BP PLC",
        "BP.L",
        "GBp",
        420.0,
        _figi("BP PLC", ("GY", "BPE5"), ("LN", "BP/")),
        {
            "longName": "BP p.l.c.",
            "country": "United Kingdom",
            "sector": "Energy",
            "currency": "GBp",
        },
    ),
    "santander": Stock(
        "ES0113900J37",
        "BANCO SANTANDER SA",
        "SAN.MC",
        "EUR",
        7.0,
        _figi("BANCO SANTANDER SA", ("GY", "BSD2"), ("IM", "1SANX"), ("SM", "SAN")),
        {
            "longName": "Banco Santander, S.A.",
            "country": "Spain",
            "sector": "Financial Services",
            "currency": "EUR",
        },
    ),
}

#: EUR<currency>=X: units of the currency per euro, roughly today's.
FX_LEVELS: dict[str, float] = {"CHF": 0.94, "GBP": 0.85, "JPY": 160.0, "SEK": 11.2}


def stock_listings(names: Iterable[str] | None = None) -> dict[str, list[dict[str, str]]]:
    """OpenFIGI listings of the stocks named (all by default), by ISIN."""
    chosen = STOCKS if names is None else {n: STOCKS[n] for n in names}
    return {s.isin: [dict(e) for e in s.figi] for s in chosen.values()}


def add_stocks(
    yahoo: FakeYahoo,
    names: Iterable[str] | None = None,
    *,
    start: date = date(2000, 1, 3),
    fx_start: date = date(2003, 1, 23),
) -> None:
    """Register the stocks named (all by default) on ``yahoo``: a price series
    per listing with its declared currency and profile, and the exchange rates
    of their currencies from ``fx_start`` (Yahoo's start for CHF and JPY)."""
    market = yahoo.market
    chosen = STOCKS if names is None else {n: STOCKS[n] for n in names}
    for stock in chosen.values():
        listings = {stock.ticker: (stock.currency, stock.last), **stock.other_listings}
        for ticker, (currency, last) in listings.items():
            if market.has(ticker):
                continue
            market.register(
                SeriesSpec(
                    key=ticker,
                    start=start,
                    annual_drift=0.07,
                    annual_vol=0.25,
                    market_beta=1.0,
                    currency=currency,
                    holidays=USD_HOLIDAYS if currency == "USD" else EUR_HOLIDAYS,
                    terminal_price=last,
                )
            )
            yahoo.currencies[ticker] = currency
        yahoo.infos[stock.ticker] = dict(stock.info)
    for currency, level in FX_LEVELS.items():
        key = f"EUR{currency}=X"
        if key not in yahoo.extra:
            yahoo.extra[key] = market.fx_series(key, fx_start, level, 0.06)
            yahoo.currencies[key] = currency


def etfcompare_holdings(http: FakeHttp, isin: str, fund: str) -> None:
    """Serve the synthetic ``fund``'s constituents (see
    :func:`~portfolio_xray.testing.holdings_universe.fund_constituents`) as the
    etfcompare answer for ``isin``, the look-through of a fund that has no
    configuration."""
    members = fund_constituents(fund)
    total = sum(c.size for c in members)
    rows = [
        {
            "name": c.name,
            "isin": c.isin,
            "weight": 100.0 * c.size / total,
            "country": c.country,
            "sector": c.sector,
            "assetClass": "EQ.STOCK",
        }
        for c in members
    ]
    body = json.dumps({"found": True, "fund": {}, "holdings": {"ok": True, "holdings": rows}})

    def answer(url: str, params: dict[str, Any]) -> FakeResponse:
        return FakeResponse(200, body.encode())

    http.add(f"https://etfcompare.eu/api/fund?q={isin}", answer)
