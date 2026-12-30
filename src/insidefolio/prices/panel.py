"""Price panels and multi-source series fetching.

The :class:`SeriesFetcher` orchestrates multiple
:class:`~insidefolio.prices.base.PriceProvider` sources according to
configuration (e.g. justETF first for portfolio ETFs, Yahoo Finance with
alternative listings and spike cleaning as fallback).
Panels are built by combining direct and extended series with
:func:`model_panel` and resampled for covariance estimation with
:func:`estimation_panel`.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Protocol

import pandas as pd

from insidefolio.diagnostics import Diagnostics
from insidefolio.prices.base import Interval, Period, PriceProvider, PriceSeries
from insidefolio.prices.cache import SeriesCache
from insidefolio.prices.cleaning import fix_scale_errors, remove_transient_spikes
from insidefolio.prices.resample import up_to
from insidefolio.prices.splice import build_extended_panel


class ToEur(Protocol):
    """``to_eur(found, interval)`` → the series of ``found`` converted to EUR.

    A series that cannot be converted comes back as quoted, good for returns
    only; with ``strict`` it is ``None``, because its level is not in euro.
    """

    def __call__(
        self, found: PriceSeries, interval: Interval, *, strict: bool = False
    ) -> pd.Series | None: ...


__all__ = [
    "FILL_DAYS",
    "MIN_GAIN_MONTHS",
    "MIN_GAIN_RATIO",
    "WEEKS_PER_YEAR",
    "HistoryWindow",
    "SeriesFetcher",
    "ShortHistory",
    "ToEur",
    "download_panel",
    "estimation_panel",
    "filled_panel",
    "history_starts",
    "model_panel",
    "short_histories",
]

WEEKS_PER_YEAR = 52
"""Annualisation factor of weekly returns: a fixed convention, so that windows
of different years annualise alike (a calendar year has 52 or 53 ISO weeks,
52.18 on average)."""

DAYS_PER_MONTH = 30.44

FILL_DAYS = 5
"""How many days a last price holds in the panel, for the holidays of its exchange."""

MIN_GAIN_MONTHS = 12
"""A position cuts the common history when, without it, the history would be
at least this many months longer..."""
MIN_GAIN_RATIO = 1.5
"""... and at least this many times as long."""

_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")


class SeriesFetcher:
    """Multi-source price fetcher with caching, source ordering and spike cleaning.

    Orchestration of one series fetch:
    1. Checks the :class:`~insidefolio.prices.cache.SeriesCache`.
    2. Tries sources in ``sources`` order (typically ``("justetf", "yahoo")``);
       the ``yahoo_only`` tickers and the exchange rates (``EURGBP=X``) are
       asked to Yahoo alone, whether or not ``sources`` lists it.
       - For ``"justetf"``: only consulted if an ISIN is known (directly or
         via ``isin_by_ticker``).
       - For ``"yahoo"``: fetches via :class:`~insidefolio.prices.yahoo.YahooProvider`
         (with alternative listings if the primary symbol is empty) and cleans
         transient spikes if ``interval == "1d"`` and a dot is present in the
         symbol. A single stock (``stocks``) keeps its spikes, which can be real
         (a crash day that rebounds): only its scale errors are repaired.
    3. Memoises results and failures in cache; a stock's series is cached as
       served and rescaled when read, so a cache kept on disk gives the same
       prices and the same warnings as a fresh fetch.
       With a ``last_day`` nothing later is returned. The sources count a
       period back from today and label a bar with its first day, so both are
       rebuilt here from the daily prices up to that day. The cache keeps the
       whole series: it serves any analysis date.
    4. Records provenance in :attr:`price_source_by_ticker` and
       :attr:`yahoo_symbol_used`.

    Implements ``__call__`` so instances can be passed directly as a
    :data:`~insidefolio.prices.splice.SeriesFetcher`.
    """

    def __init__(
        self,
        sources: Sequence[str] = ("justetf", "yahoo"),
        *,
        yahoo: PriceProvider | None = None,
        justetf: PriceProvider | None = None,
        cache: SeriesCache | None = None,
        isin_by_ticker: Mapping[str, str] | None = None,
        yahoo_only: Collection[str] = (),
        stocks: Collection[str] = (),
        spike_threshold: float | None = 0.08,
        diagnostics: Diagnostics | None = None,
        to_eur: ToEur | None = None,
        last_day: date | None = None,
    ) -> None:
        self.sources = list(sources)
        #: The last day to return (an analysis date in the past); ``None``: no limit.
        self.last_day = last_day
        #: Converts a fetched series to euro; ``None`` leaves every series as fetched.
        self.to_eur = to_eur
        self.yahoo = yahoo
        self.justetf = justetf
        self.cache = SeriesCache() if cache is None else cache
        self.isin_by_ticker = dict(isin_by_ticker) if isin_by_ticker is not None else {}
        #: Tickers asked to Yahoo alone (single stocks: justETF lists funds).
        self.yahoo_only = frozenset(yahoo_only)
        #: Single stocks: never cleaned of spikes, only of scale errors.
        self.stocks = frozenset(stocks)
        self.spike_threshold = spike_threshold
        self.diagnostics = Diagnostics() if diagnostics is None else diagnostics
        #: Requested ticker -> provenance label, e.g. "justETF" or "Yahoo (SWDA.MI)"
        self.price_source_by_ticker: dict[str, str] = {}
        #: Requested ticker -> alternative Yahoo symbol actually used
        self.yahoo_symbol_used: dict[str, str] = {}
        #: Yahoo symbol of a stock -> what its daily prices are multiplied by
        #: (``None``: nothing to repair).
        self._scale: dict[str, pd.Series | None] = {}

    def fetch(
        self, symbol: str, period: Period = "max", interval: Interval = "1d"
    ) -> PriceSeries | None:
        """Fetch the :class:`PriceSeries` for ``symbol``, consulting the cache
        and trying configured sources in order."""
        if self.last_day is None:
            return self._repaired(symbol, period, interval)
        found = self._repaired(symbol, "max", "1d")
        if found is None:
            return None
        series = up_to(found.series, self.last_day, period, interval)
        return None if series is None else replace(found, series=series)

    def _repaired(self, symbol: str, period: Period, interval: Interval) -> PriceSeries | None:
        """The series as served, a stock's without its scale errors."""
        found = self._served(symbol, period, interval)
        if found is None or symbol not in self.stocks:
            return found
        return replace(found, series=self._on_scale(found, symbol, interval))

    def _served(self, symbol: str, period: Period, interval: Interval) -> PriceSeries | None:
        """The series from the cache or the sources, a stock's not yet rescaled."""
        key = (symbol, period, interval)
        # stocks and exchange rates are on Yahoo, whatever the sources of the ETFs
        only_yahoo = symbol in self.yahoo_only or symbol.endswith("=X")
        sources = ("yahoo",) if only_yahoo else tuple(self.sources)
        if self.cache.contains(key):
            cached = self.cache.get(key)
            # one kept on disk may come from a source no longer configured
            if cached is None or cached.source in sources:
                self._note_source(symbol, cached)
                return cached

        result: PriceSeries | None = None
        for src in sources:
            if src == "justetf" and self.justetf is not None:
                isin = self.isin_by_ticker.get(symbol)
                if isin is None and _ISIN_RE.match(symbol):
                    isin = symbol
                if isin is not None:
                    ps = self.justetf.fetch(isin, period=period, interval=interval)
                    if ps is not None and len(ps.series) > 0:
                        result = PriceSeries(
                            series=ps.series,
                            symbol=symbol,
                            source="justetf",
                            resolved_symbol=None,
                            currency=ps.currency or "EUR",
                        )
                        break

            elif src == "yahoo" and self.yahoo is not None:
                ps = self.yahoo.fetch(symbol, period=period, interval=interval)
                if ps is not None and len(ps.series) > 0:
                    used = ps.resolved_symbol or ps.symbol
                    series = ps.series
                    if (
                        symbol not in self.stocks
                        and interval == "1d"
                        and "." in used
                        and self.spike_threshold is not None
                    ):
                        series = remove_transient_spikes(
                            series,
                            label=used,
                            threshold=self.spike_threshold,
                            diagnostics=self.diagnostics,
                        )

                    result = PriceSeries(
                        series=series,
                        symbol=symbol,
                        source="yahoo",
                        resolved_symbol=ps.resolved_symbol,
                        currency=ps.currency,
                    )
                    break

        self.cache.put(key, result)
        self._note_source(symbol, result)
        return result

    def _note_source(self, symbol: str, found: PriceSeries | None) -> None:
        """Record where the prices of ``symbol`` come from, cached or not."""
        if found is None:
            return
        if symbol in self.isin_by_ticker:
            self.price_source_by_ticker[symbol] = found.label
        if found.source == "yahoo" and found.resolved_symbol not in (None, symbol):
            self.yahoo_symbol_used[symbol] = str(found.resolved_symbol)

    def _on_scale(self, found: PriceSeries, symbol: str, interval: Interval) -> pd.Series:
        """The series of a stock without its scale errors.

        The whole daily history decides, once, and every bar follows it by
        date: a collapse of several days looks like one jump in a weekly bar.
        """
        series, used = found.series, found.resolved_symbol or found.symbol
        if used not in self._scale:
            self._scale[used] = None
            whole = self._served(symbol, "max", "1d")
            if whole is not None and (whole.resolved_symbol or whole.symbol) == used:
                fixed = fix_scale_errors(whole.series, label=used, diagnostics=self.diagnostics)
                if fixed is not whole.series:
                    self._scale[used] = (fixed / whole.series).fillna(1.0)  # 0 / 0
        scale = self._scale[used]
        if scale is None:
            return series
        # a bar is labelled with its first day and holds the close of its last
        last_day = pd.DatetimeIndex(series.index)
        if interval == "1wk":
            last_day = last_day + pd.Timedelta(days=6)
        elif interval == "1mo":
            last_day = last_day + pd.offsets.MonthEnd(1)
        at = pd.DatetimeIndex(scale.index).searchsorted(last_day, side="right") - 1
        factors = scale.to_numpy(dtype=float)[at.clip(min=0)]
        return pd.Series(series.to_numpy() * factors, index=series.index, name=series.name)

    def get(
        self, symbol: str, period: Period = "max", interval: Interval = "1d"
    ) -> pd.Series | None:
        """Fetch the close-price series for ``symbol``."""
        ps = self.fetch(symbol, period=period, interval=interval)
        return None if ps is None else ps.series.copy()

    def get_eur(
        self,
        symbol: str,
        period: Period = "max",
        interval: Interval = "1d",
        *,
        strict: bool = False,
    ) -> pd.Series | None:
        """The close-price series for ``symbol`` in euro.

        The one place where prices are converted: the currency is that of the
        series as served (see :func:`insidefolio.prices.fx.series_currency`),
        so a justETF series stays as it is and a Yahoo alternative listing
        counts in its own currency. The cache keeps the series as fetched.
        Without a rate the series stays as quoted, which its returns can bear;
        a price used as an amount needs ``strict``: then it is ``None``.
        """
        ps = self.fetch(symbol, period=period, interval=interval)
        if ps is None:
            return None
        if self.to_eur is None or len(ps.series) == 0:
            return ps.series.copy()
        if strict:
            return self.to_eur(ps, interval, strict=True)
        return self.to_eur(ps, interval)

    def __call__(
        self, symbol: str, period: Period = "max", interval: Interval = "1d"
    ) -> pd.Series | None:
        """Callable protocol matching :data:`~insidefolio.prices.splice.SeriesFetcher`."""
        return self.get(symbol, period=period, interval=interval)


def download_panel(
    tickers: Sequence[str],
    fetcher: Callable[[str, Period, Interval], pd.Series | None],
    period: Period = "10y",
    interval: Interval = "1d",
) -> pd.DataFrame:
    """Download a panel of prices without proxy extension.

    Returns a :class:`pandas.DataFrame` indexed by ascending date containing all
    tickers for which data was found.
    """
    series: dict[str, pd.Series] = {}
    for t in tickers:
        s = fetcher(t, period, interval)
        if s is not None and len(s) > 0:
            series[t] = s
    return pd.DataFrame(series).sort_index() if series else pd.DataFrame()


def filled_panel(
    panel: pd.DataFrame, *, years: int | None = None, ffill_limit: int = FILL_DAYS
) -> pd.DataFrame:
    """The weekdays of ``panel``, of its last ``years`` when given, with each
    price held for up to ``ffill_limit`` days. The rows without a missing price
    are those of :func:`model_panel`; here there may be none."""
    px = panel.sort_index()
    # justETF can repeat the NAV on Saturdays and Sundays: weekdays only (v4.10).
    px = px.loc[pd.DatetimeIndex(px.index).day_of_week < 5]
    if years is not None and len(px):
        px = px[px.index >= px.index[-1] - pd.DateOffset(years=years)]
    # only forward, for exchange holidays
    return px.ffill(limit=ffill_limit)


def model_panel(
    panel_or_tickers: pd.DataFrame | Sequence[str],
    *,
    years: int | None = None,
    tickers: Sequence[str] | None = None,
    fetch: Callable[[str, Period, Interval], pd.Series | None] | None = None,
    proxies: Mapping[str, str | None] | None = None,
    fallbacks: Mapping[str, str | None] | None = None,
    min_months_direct: int = 24,
    use_extension: bool = True,
    ffill_limit: int = FILL_DAYS,
    diagnostics: Diagnostics | None = None,
) -> pd.DataFrame:
    """Build or prepare the daily model price panel.

    Cuts the common history to ``years`` (measured from the last observation date
    backwards), forwards-fills missing dates for non-overlapping exchange holidays
    (up to ``ffill_limit`` days, default 5), and drops any remaining NaNs across assets.
    Crucially: **never back-fills (no ``bfill``)**, avoiding the distortion of
    artificially zero-volatility early periods for young funds.

    Parameters
    ----------
    panel_or_tickers:
        Either an existing DataFrame of prices or a sequence of ticker strings.
        If tickers are passed, ``fetch`` must be provided; it returns the
        series already in euro (e.g. :meth:`SeriesFetcher.get_eur`).
    years:
        Number of look-back years from the last common date (e.g. 10). If ``None``,
        the full available panel is used.
    tickers:
        Optional subset/ordering of tickers to select.
    ffill_limit:
        Maximum consecutive missing days forward-filled (default 5).
    """
    if isinstance(panel_or_tickers, pd.DataFrame):
        px = panel_or_tickers
    else:
        if fetch is None:
            raise ValueError("fetch must be provided when passing ticker sequence")
        tkrs = list(panel_or_tickers)
        px_ext, _ = build_extended_panel(
            tkrs,
            fetch,
            proxies or {},
            fallbacks or {},
            interval="1d",
            min_months_direct=min_months_direct,
            use_extension=use_extension,
            diagnostics=diagnostics,
        )
        if px_ext is None:
            raise RuntimeError("No prices available (data source unreachable?)")
        px = px_ext

    if tickers is not None:
        missing = [t for t in tickers if t not in px.columns]
        if missing:
            raise RuntimeError(f"Missing price series for: {missing}")
        px = px[list(tickers)]

    px = filled_panel(px, years=years, ffill_limit=ffill_limit)
    if len(px) == 0:
        raise RuntimeError("Empty price panel")

    px = px.dropna()  # the dates where any asset is missing
    if len(px) == 0:
        raise RuntimeError("No common dates across all tickers in the specified window")

    return px


def estimation_panel(
    panel: pd.DataFrame,
    weekly: bool = True,
) -> tuple[pd.DataFrame, int]:
    """Resample price panel for covariance estimation.

    When ``weekly=True`` (default), resamples to Friday closes (``W-FRI``),
    reducing spurious decorrelation between US and European markets due to time-zone
    closing differences, and returns annual frequency :data:`WEEKS_PER_YEAR`. Otherwise returns the
    daily panel unchanged with annual frequency 252.
    """
    if weekly:
        return panel.resample("W-FRI").last().dropna(), WEEKS_PER_YEAR
    return panel, 252


# ------------------------------------------------------------- common history
@dataclass(frozen=True)
class HistoryWindow:
    """The dates a price panel spans."""

    start: date
    end: date

    @property
    def months(self) -> float:
        """Length in months."""
        return (self.end - self.start).days / DAYS_PER_MONTH

    @classmethod
    def of(cls, panel: pd.DataFrame) -> HistoryWindow:
        """The window of ``panel`` (a non-empty, date-indexed frame)."""
        return cls(pd.Timestamp(panel.index[0]).date(), pd.Timestamp(panel.index[-1]).date())


@dataclass(frozen=True)
class ShortHistory:
    """A position whose late first price cuts the history every position is
    measured on."""

    ticker: str
    start: pd.Timestamp
    """Its own first price, not the start of the common history: that is the
    latest of all."""
    start_without: pd.Timestamp
    """Where the common history would start without it and without ``together``."""
    together: tuple[str, ...]
    """The other positions that have to go with it: those that start later, and
    those of its own group, which may start a little earlier."""


def history_starts(panel: pd.DataFrame) -> dict[str, pd.Timestamp]:
    """The first price of each column of ``panel`` (before any alignment)."""
    index = pd.DatetimeIndex(panel.index)
    starts: dict[str, pd.Timestamp] = {}
    for column in panel.columns:
        present = index[panel[column].notna().to_numpy()]
        if len(present):
            starts[str(column)] = present[0]
    return starts


def short_histories(
    starts: Mapping[str, pd.Timestamp],
    end: pd.Timestamp,
    *,
    min_gain_months: float = MIN_GAIN_MONTHS,
    min_ratio: float = MIN_GAIN_RATIO,
) -> list[ShortHistory]:
    """The positions that cut the common history in a relevant way.

    The common history starts at the latest first price. The positions that
    start latest, together with those starting less than ``min_gain_months``
    before the next one (several young stocks: without any single one nothing
    changes, without all of them a lot does), are a group. The group is
    reported when leaving it out would make the history at least
    ``min_gain_months`` longer *and* ``min_ratio`` times as long, each member
    with the start the others would give; the search then goes on from that
    longer history, so a staircase of young positions is reported step by
    step. Nothing is removed from any calculation: this only says why the
    window is short.
    """
    ordered = sorted(starts.items(), key=lambda item: (item[1], item[0]), reverse=True)
    found: list[ShortHistory] = []
    removed: list[str] = []
    current = 0
    while current < len(ordered) - 1:
        k = current + 1
        while k < len(ordered) and _months(ordered[k][1], ordered[k - 1][1]) < min_gain_months:
            k += 1
        if k == len(ordered):
            break
        window = _months(ordered[current][1], end)
        longer = _months(ordered[k][1], end)
        if longer - window < min_gain_months or longer < min_ratio * window:
            break
        group = [ticker for ticker, _ in ordered[current:k]]
        for ticker, start in ordered[current:k]:
            others = (*removed, *(g for g in group if g != ticker))
            found.append(ShortHistory(ticker, start, ordered[k][1], tuple(others)))
        removed += group
        current = k
    return found


def _months(start: pd.Timestamp, end: pd.Timestamp) -> float:
    return (end - start).days / DAYS_PER_MONTH
