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

import hashlib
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
from insidefolio.prices.resample import cut_and_resample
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
    1. Tries sources in ``sources`` order (typically ``("justetf", "yahoo")``);
       the ``yahoo_only`` tickers and the exchange rates (``EURGBP=X``) are
       asked to Yahoo alone, whether or not ``sources`` lists it.
       - For ``"justetf"``: only consulted if an ISIN is known (directly or
         via ``isin_by_ticker``).
       - For ``"yahoo"``: fetches via :class:`~insidefolio.prices.yahoo.YahooProvider`
         (with alternative listings if the primary symbol is empty).
       Each answer, failures included, goes in the
       :class:`~insidefolio.prices.cache.SeriesCache` as the source gave it,
       under the name of that source (and, for Yahoo, of the listings it may
       fall back to): the cache serves any analysis date, any order of the
       sources and any ``spike_threshold``.
    2. With a ``last_day``, drops what is later; a source with nothing left
       gives way to the next one. The sources count a period back from today
       and label a bar with its first day, so both are rebuilt here from the
       daily prices up to that day.
    3. Repairs what is left, so no later price changes an earlier one: the
       transient spikes of a Yahoo series if ``interval == "1d"`` and a dot is
       present in the symbol. A single stock (``stocks``) keeps its spikes,
       which can be real (a crash day that rebounds): only its scale errors are
       repaired. The result is kept for the run, so each repair is said once.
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
        alternatives: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self.sources = list(sources)
        self._last_day = last_day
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
        #: The alternative listings the Yahoo source was given: they decide what
        #: it answers, so a cached answer holds for the same ones only.
        self.alternatives = dict(alternatives or {})
        self.spike_threshold = spike_threshold
        self.diagnostics = Diagnostics() if diagnostics is None else diagnostics
        #: Requested ticker -> provenance label, e.g. "justETF" or "Yahoo (SWDA.MI)"
        self.price_source_by_ticker: dict[str, str] = {}
        #: Requested ticker -> alternative Yahoo symbol actually used
        self.yahoo_symbol_used: dict[str, str] = {}
        #: Yahoo symbol of a stock -> what its daily prices are multiplied by
        #: (``None``: nothing to repair).
        self._scale: dict[str, pd.Series | None] = {}
        #: The series of this run, cut at ``last_day`` and repaired.
        self._ready: dict[tuple[str, Period, Interval], PriceSeries | None] = {}

    @property
    def last_day(self) -> date | None:
        """The last day to return (an analysis date in the past); ``None``: no limit.

        Fixed, because the repairs kept and the rates of ``to_eur`` hold for
        this day only. Another date needs another fetcher: with the same
        ``cache`` it downloads nothing again.
        """
        return self._last_day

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
        series = cut_and_resample(found.series, period, interval)
        return None if series is None else replace(found, series=series)

    def _repaired(self, symbol: str, period: Period, interval: Interval) -> PriceSeries | None:
        """The known prices without their errors (a copy)."""
        key = (symbol, period, interval)
        if key not in self._ready:
            found = self._known(symbol, period, interval)
            if found is not None:
                found = replace(found, series=self._clean(found, symbol, interval))
            self._ready[key] = found
        ready = self._ready[key]
        return None if ready is None else replace(ready, series=ready.series.copy())

    def _clean(self, found: PriceSeries, symbol: str, interval: Interval) -> pd.Series:
        """The series of ``found`` without scale errors (a stock) or spikes."""
        if symbol in self.stocks:
            return self._on_scale(found, symbol, interval)
        used = found.resolved_symbol or found.symbol
        if (
            found.source == "yahoo"
            and interval == "1d"
            and "." in used
            and self.spike_threshold is not None
        ):
            return remove_transient_spikes(
                found.series,
                label=used,
                threshold=self.spike_threshold,
                diagnostics=self.diagnostics,
            )
        return found.series

    def _known(self, symbol: str, period: Period, interval: Interval) -> PriceSeries | None:
        """The series, not yet repaired, of the first source that has prices up
        to ``last_day``."""
        # stocks and exchange rates are on Yahoo, whatever the sources of the ETFs
        only_yahoo = symbol in self.yahoo_only or symbol.endswith("=X")
        for source in ("yahoo",) if only_yahoo else self.sources:
            found = self._raw(source, symbol, period, interval)
            if found is not None and self.last_day is not None:
                until = found.series.index <= pd.Timestamp(self.last_day)
                found = replace(found, series=found.series[until])
            if found is not None and len(found.series) > 0:
                self._note_source(symbol, found)
                return found
        return None

    def _raw(
        self, source: str, symbol: str, period: Period, interval: Interval
    ) -> PriceSeries | None:
        """The whole series as ``source`` gives it, from the cache or asked now."""
        provider, asked, name = self.yahoo, symbol, self._yahoo_name(symbol)
        if source == "justetf":
            isin = self.isin_by_ticker.get(symbol)
            if isin is None and _ISIN_RE.match(symbol):
                isin = symbol
            if isin is None:
                return None
            provider, asked, name = self.justetf, isin, f"justetf:{isin}"
        elif source != "yahoo":
            return None
        if provider is None:
            return None

        def ask() -> PriceSeries | None:
            answer = provider.fetch(asked, period=period, interval=interval)
            # an empty answer is a failure, never kept on disk
            return answer if answer is not None and len(answer.series) > 0 else None

        found = self.cache.get_or_fetch((name, period, interval), ask)
        if found is None:
            return None
        if source == "justetf":
            return replace(
                found,
                symbol=symbol,
                source=source,
                resolved_symbol=None,
                currency=found.currency or "EUR",
            )
        return replace(found, symbol=symbol, source=source)

    def _yahoo_name(self, symbol: str) -> str:
        """The name in the cache of what Yahoo answers for ``symbol``: a stock
        and a fund, or other alternatives, may be served another listing."""
        kind = "stock" if symbol in self.stocks else "fund"
        listings = "\x1f".join((kind, *self.alternatives.get(symbol, ())))
        return f"yahoo:{symbol}:{hashlib.sha1(listings.encode('utf-8')).hexdigest()[:10]}"

    def _note_source(self, symbol: str, found: PriceSeries) -> None:
        """Record where the prices of ``symbol`` come from, cached or not."""
        if symbol in self.isin_by_ticker:
            self.price_source_by_ticker[symbol] = found.label
        if found.source == "yahoo" and found.resolved_symbol not in (None, symbol):
            self.yahoo_symbol_used[symbol] = str(found.resolved_symbol)

    def _on_scale(self, found: PriceSeries, symbol: str, interval: Interval) -> pd.Series:
        """The series of a stock without its scale errors.

        The whole daily history known decides, once, and every bar follows it by
        date: a collapse of several days looks like one jump in a weekly bar.
        """
        series, used = found.series, found.resolved_symbol or found.symbol
        if used not in self._scale:
            self._scale[used] = None
            whole = self._known(symbol, "max", "1d")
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
