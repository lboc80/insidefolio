"""A single stock, looked through: one company, all of it.

A stock holds only itself, so its look-through is one row: the company's
official name, its ISIN, country and sector, weight 100, not residual. The
name, country and sector come from the company profile Yahoo gives
(``yfinance.Ticker(...).info``), remembered in a JSON file for
``lookthrough.cache_days`` days. A profile that cannot be fetched (a network
error, an empty answer) is not stored, so the next run asks again.

Without a country the one of the ISIN is used, an estimate (an ADR's ISIN is
American whatever the company); without a sector the row has none. The
company counts as fully covered either way.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.json_store import read_entries, write_entries
from portfolio_xray.lookthrough.base import HOLDING_COLUMNS, RESIDUAL_COLUMN
from portfolio_xray.lookthrough.fetch import FundHoldings
from portfolio_xray.lookthrough.normalize import UNKNOWN, canonical_country, canonical_sector

__all__ = [
    "STOCK_NOTE",
    "CachedProfiles",
    "StockProfile",
    "country_of_isin",
    "stock_holdings",
    "yahoo_profile",
]

STOCK_NOTE = "single stock"
"""The coverage note of a stock: exact by construction, like a manual file."""


@dataclass(frozen=True)
class StockProfile:
    """What Yahoo says about a company (``None`` where it says nothing)."""

    name: str | None = None
    country: str | None = None
    sector: str | None = None

    @property
    def empty(self) -> bool:
        return self.name is None and self.country is None and self.sector is None


def yahoo_profile(ticker: str) -> StockProfile | None:
    """The profile of ``ticker`` on Yahoo; ``None`` when it cannot be fetched."""
    import yfinance as yf

    try:
        info: Any = yf.Ticker(ticker).info
    except Exception:  # a network or parsing error: ask again next time
        return None
    if not isinstance(info, dict):
        return None

    def text(*keys: str) -> str | None:
        for key in keys:
            value = info.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    profile = StockProfile(
        name=text("longName", "shortName"),
        country=text("country"),
        sector=text("sector"),
    )
    return None if profile.empty else profile


class CachedProfiles:
    """``fetch`` (ticker to profile) with a file in front of it, keyed by ISIN."""

    def __init__(
        self,
        path: Path,
        ttl_days: int,
        fetch: Callable[[str], StockProfile | None] = yahoo_profile,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.path = path
        self.ttl = timedelta(days=ttl_days)
        self.fetch = fetch
        self.now = now
        self._entries: dict[str, dict[str, object]] | None = None

    def __call__(self, isin: str, tickers: Sequence[str]) -> StockProfile | None:
        """The profile of the stock ``isin``, asked of its ``tickers`` in turn
        until one has a country and a sector."""
        if self._entries is None:
            self._entries = read_entries(self.path)
        cached = self._fresh(self._entries.get(isin))
        if cached is not None:
            return cached
        best: StockProfile | None = None
        for ticker in tickers:
            found = self.fetch(ticker)
            if found is None:
                continue
            if best is None or (found.country and found.sector):
                best = found
            if found.country and found.sector:
                break
        if best is not None:
            self._entries[isin] = {"stored_at": self.now().isoformat(), "profile": asdict(best)}
            write_entries(self.path, self._entries)
        return best

    def _fresh(self, entry: dict[str, object] | None) -> StockProfile | None:
        if entry is None:
            return None
        try:
            stored_at = datetime.fromisoformat(str(entry["stored_at"]))
            if self.now() - stored_at > self.ttl:
                return None
            raw = entry["profile"]
            assert isinstance(raw, dict)
            return StockProfile(**{k: (None if v is None else str(v)) for k, v in raw.items()})
        except (KeyError, ValueError, TypeError, AssertionError):
            return None


def country_of_isin(isin: str) -> str:
    """The country of an ISIN's first two letters, :data:`UNKNOWN` when they
    do not name one (``XS``, ``EU``, a code the table does not know)."""
    code = isin[:2]
    country = canonical_country(code.lower())
    return UNKNOWN if country.lower() == code.lower() else country


def stock_holdings(
    ticker: str,
    isin: str,
    name: str,
    profile: StockProfile | None,
    diagnostics: Diagnostics | None = None,
) -> FundHoldings:
    """The look-through of a stock: one row, itself, 100 %.

    ``name`` (the name in the portfolio file) stands in for the official one
    when the profile has none. A missing country is estimated from the ISIN
    (``lookthrough_stock_country_estimated``), a missing sector left unknown
    (``lookthrough_stock_sector_missing``).
    """
    diag = diagnostics if diagnostics is not None else Diagnostics()
    profile = profile or StockProfile()
    official = profile.name or name
    country = canonical_country(profile.country) if profile.country else UNKNOWN
    if country == UNKNOWN:
        country = country_of_isin(isin)
        diag.warn(
            "lookthrough_stock_country_estimated",
            f"{official} ({ticker}): Yahoo gives no country, so it is estimated from the ISIN"
            f" ({country}); its currency exposure follows from it",
            ticker=ticker,
            name=official,
            country=country,
        )
    sector = canonical_sector(profile.sector) if profile.sector else UNKNOWN
    if sector == UNKNOWN:
        diag.info(
            "lookthrough_stock_sector_missing",
            f"{official} ({ticker}): Yahoo gives no sector, so it is counted under n/a",
            ticker=ticker,
            name=official,
        )
    row = dict(zip(HOLDING_COLUMNS, (official, isin, country, sector, 100.0), strict=True))
    frame = pd.DataFrame([{**row, RESIDUAL_COLUMN: False}])
    return FundHoldings(frame, "Yahoo", None, STOCK_NOTE, "stock")
