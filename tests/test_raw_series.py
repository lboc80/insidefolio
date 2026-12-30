"""Raw series first, then the choice of the source, the analysis date and the
repairs: no later price changes an earlier one, a source without prices on the
date gives way to the next, and the disk cache never changes a result."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from insidefolio.prices.base import Interval, Period, PriceSeries
from insidefolio.prices.cache import SeriesCache
from insidefolio.prices.panel import SeriesFetcher
from insidefolio.prices.resample import cut_and_resample

ETF, ISIN = "ETF.DE", "IE0000000009"
STOCK = "STK.L"
SPIKE = [100.0, 100.0, 120.0, 100.0]
FLAT = [100.0] * 4
BARS: list[tuple[Period, Interval]] = [("max", "1d"), ("1y", "1d"), ("5y", "1wk"), ("max", "1mo")]


def daily(values: list[float], start: str = "2024-01-01") -> pd.Series:
    return pd.Series(values, index=pd.bdate_range(start, periods=len(values)), dtype=float)


class Source:
    """A price source with one daily series per symbol, counting the requests."""

    def __init__(self, name: str, **series: pd.Series) -> None:
        self.name = name
        self.series = {k.replace("_", "."): s for k, s in series.items()}
        self.calls: list[tuple[str, Period, Interval]] = []

    def fetch(
        self, symbol: str, period: Period = "max", interval: Interval = "1d"
    ) -> PriceSeries | None:
        self.calls.append((symbol, period, interval))
        found = cut_and_resample(self.series.get(symbol), period, interval)
        return None if found is None else PriceSeries(found, symbol, self.name, None, "EUR")


def fetcher(
    yahoo: Source,
    justetf: Source | None = None,
    *,
    last_day: date | None = None,
    folder: Path | None = None,
    cache: SeriesCache | None = None,
    threshold: float | None = 0.08,
    isin: str = ISIN,
) -> SeriesFetcher:
    return SeriesFetcher(
        ("yahoo",) if justetf is None else ("justetf", "yahoo"),
        yahoo=yahoo,
        justetf=justetf,
        cache=SeriesCache(folder) if cache is None else cache,
        isin_by_ticker={ETF: isin},
        yahoo_only={STOCK},
        stocks={STOCK},
        spike_threshold=threshold,
        last_day=last_day,
    )


def prices(source: SeriesFetcher, symbol: str = ETF) -> list[float] | None:
    found = source.get(symbol)
    return None if found is None else found.tolist()


# ------------------------------------------------------- no later price is used
def test_a_spike_that_reverts_after_the_date_is_not_known_yet() -> None:
    yahoo = Source("yahoo", ETF_DE=daily(SPIKE))
    source = fetcher(yahoo, last_day=date(2024, 1, 3))
    assert prices(source) == [100.0, 100.0, 120.0]
    assert not source.diagnostics
    after = fetcher(yahoo, last_day=date(2024, 1, 4))
    assert prices(after) == FLAT
    assert after.diagnostics.codes() == ["spikes_removed"]


def test_a_scale_error_that_ends_after_the_date_is_not_known_yet() -> None:
    # a hundredfold fall may be real until the price comes back
    served = daily([100.0] * 30 + [1.0] * 5 + [100.0] * 5)
    last = served.index[32].date()
    source = fetcher(Source("yahoo", STK_L=served), last_day=last)
    assert prices(source, STOCK) == [100.0] * 30 + [1.0] * 3
    assert source.diagnostics.codes() == ["scale_jump_kept"]


# the date falls in a bad stretch, in the middle of a week and of a month
DAY = 57
WITH_LATER = {
    ETF: daily([100.0] * 20 + [130.0] * 2 + [101.0] * (DAY - 23) + [140.0] * 3 + [101.0] * 40),
    STOCK: daily([100.0] * 20 + [1.0] * 2 + [101.0] * (DAY - 23) + [1.01] * 3 + [101.0] * 40),
}


@pytest.mark.parametrize("cached", [False, True], ids=["memory", "disk"])
@pytest.mark.parametrize("symbol", [ETF, STOCK])
def test_later_prices_change_no_bar_and_no_diagnostic(
    symbol: str, cached: bool, tmp_path: Path
) -> None:
    whole = WITH_LATER[symbol]
    last_day = whole.index[DAY].date()
    known = whole.iloc[: DAY + 1]
    assert last_day.weekday() < 4 and whole.iloc[DAY] != whole.iloc[DAY + 1 + 2]

    def run(series: pd.Series, name: str) -> tuple[list[pd.Series], list[object]]:
        folder = tmp_path / name if cached else None
        yahoo = Source("yahoo", **{symbol.replace(".", "_"): series})
        if cached:  # the second run reads what the first one wrote
            fetcher(yahoo, last_day=last_day, folder=folder).get(symbol)
            yahoo.calls.clear()
        source = fetcher(yahoo, last_day=last_day, folder=folder)
        bars = [source.get(symbol, period, interval) for period, interval in BARS]
        assert not (cached and yahoo.calls)
        return [b for b in bars if b is not None], list(source.diagnostics)

    (now, said_now), (then, said_then) = run(whole, "whole"), run(known, "known")
    assert len(now) == len(then) == len(BARS)
    for a, b in zip(now, then, strict=True):
        pd.testing.assert_series_equal(a, b, check_freq=False, check_names=False)
    assert said_now == said_then
    assert said_now  # the first bad stretch was repaired, and said


# ------------------------------------------------- a source without the date
THEN, NOW = date(2024, 1, 2), None
OLD, YOUNG = daily([50.0] * 400), daily([70.0] * 90, start="2025-03-03")


def _both(justetf: pd.Series = YOUNG, yahoo: pd.Series = OLD) -> tuple[Source, Source]:
    return Source("yahoo", ETF_DE=yahoo), Source("justetf", **{ISIN: justetf})


def test_a_source_that_starts_after_the_date_gives_way_to_the_next() -> None:
    yahoo, justetf = _both()
    source = fetcher(yahoo, justetf, last_day=THEN)
    assert prices(source) == [50.0, 50.0]
    assert justetf.calls and yahoo.calls
    assert source.price_source_by_ticker == {ETF: f"Yahoo ({ETF})"}


def test_no_source_reaches_the_date() -> None:
    yahoo, justetf = _both(yahoo=YOUNG)
    source = fetcher(yahoo, justetf, last_day=THEN)
    assert prices(source) is None and prices(source) is None
    assert len(justetf.calls) == len(yahoo.calls) == 1  # asked once
    assert source.price_source_by_ticker == {}


def test_the_first_source_is_kept_when_it_reaches_the_date() -> None:
    yahoo, justetf = _both(justetf=daily([70.0] * 400))
    source = fetcher(yahoo, justetf, last_day=THEN)
    assert prices(source) == [70.0, 70.0]
    assert not yahoo.calls
    assert source.price_source_by_ticker == {ETF: "justETF"}


@pytest.mark.parametrize("order", [(THEN, NOW), (NOW, THEN)], ids=["past first", "today first"])
def test_analyses_of_different_dates_share_the_disk_cache(
    order: tuple[date | None, ...], tmp_path: Path
) -> None:
    yahoo, justetf = _both()
    expected = {THEN: (50.0, f"Yahoo ({ETF})"), NOW: (70.0, "justETF")}
    for last_day in (*order, *order):
        source = fetcher(yahoo, justetf, last_day=last_day, folder=tmp_path)
        found = prices(source)
        assert found is not None
        assert (found[-1], source.price_source_by_ticker[ETF]) == expected[last_day]
    assert len(justetf.calls) == len(yahoo.calls) == 1  # one download each, for four runs


def test_a_cached_fallback_does_not_replace_the_first_source(tmp_path: Path) -> None:
    yahoo, justetf = _both()
    assert prices(fetcher(yahoo, folder=tmp_path)) == OLD.tolist()  # Yahoo alone
    assert prices(fetcher(yahoo, justetf, folder=tmp_path)) == YOUNG.tolist()


def test_a_ticker_moved_to_another_isin_does_not_read_the_old_fund(tmp_path: Path) -> None:
    other = "IE0000000017"
    justetf = Source("justetf", **{ISIN: daily([70.0] * 9), other: daily([30.0] * 9)})
    yahoo = Source("yahoo")
    assert prices(fetcher(yahoo, justetf, folder=tmp_path)) == [70.0] * 9
    assert prices(fetcher(yahoo, justetf, folder=tmp_path, isin=other)) == [30.0] * 9


def test_a_fund_known_only_by_its_isin_is_asked_to_justetf() -> None:
    unmapped = "IE0000000017"
    yahoo, justetf = Source("yahoo"), Source("justetf", **{unmapped: daily([30.0] * 9)})
    assert prices(fetcher(yahoo, justetf), unmapped) == [30.0] * 9
    assert justetf.calls == [(unmapped, "max", "1d")] and not yahoo.calls


# ------------------------------------------------------- one date per fetcher
def test_the_date_of_a_fetcher_cannot_change() -> None:
    source = fetcher(Source("yahoo", ETF_DE=daily(SPIKE)), last_day=date(2024, 1, 3))
    for other in (None, date(2024, 1, 4)):
        with pytest.raises(AttributeError):
            source.last_day = other  # type: ignore[misc]
    assert source.last_day == date(2024, 1, 3)
    assert prices(source) == [100.0, 100.0, 120.0]


FIRST, SECOND = date(2024, 2, 15), date(2024, 2, 28)
SERVED = {
    "spike": (ETF, daily([100.0] * 32 + [130.0] * 3 + [100.0] * 20), None),
    "scale error": (STOCK, daily([100.0] * 32 + [1.0] * 3 + [100.0] * 20), None),
    "other source": (ETF, daily([50.0] * 55), daily([70.0] * 40, start="2024-02-20")),
    "not listed yet": (ETF, daily([50.0] * 40, start="2024-02-20"), None),
}


@pytest.mark.parametrize("name", SERVED)
@pytest.mark.parametrize(
    "dates",
    [(None, FIRST), (FIRST, None), (FIRST, SECOND), (SECOND, FIRST)],
    ids=["today-past", "past-today", "forward", "back"],
)
def test_fetchers_of_two_dates_share_the_downloads_and_nothing_else(
    dates: tuple[date | None, date | None], name: str
) -> None:
    symbol, on_yahoo, on_justetf = SERVED[name]

    def sources() -> tuple[Source, Source]:
        funds = {} if on_justetf is None else {ISIN: on_justetf}
        return Source("yahoo", **{symbol.replace(".", "_"): on_yahoo}), Source("justetf", **funds)

    shared, cache = sources(), SeriesCache()
    seen = []
    for last_day in dates:
        one = fetcher(*shared, last_day=last_day, cache=cache)
        alone = fetcher(*sources(), last_day=last_day)
        seen.append(prices(one, symbol))
        assert seen[-1] == prices(alone, symbol)
        assert list(one.diagnostics) == list(alone.diagnostics)
        assert one.price_source_by_ticker == alone.price_source_by_ticker
        assert one.yahoo_symbol_used == alone.yahoo_symbol_used
    assert seen[0] != seen[1]
    # the raw series, and the failures, were asked once for both dates
    assert all(len(source.calls) == len(set(source.calls)) for source in shared)


# ------------------------------------------- the cache and the spike threshold
@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (0.08, None, SPIKE),
        (None, 0.08, FLAT),
        (0.08, 0.25, SPIKE),
        (0.25, 0.08, FLAT),
        (0.08, 0.08, FLAT),
    ],
)
def test_a_cached_series_follows_the_current_threshold(
    before: float | None, after: float | None, expected: list[float], tmp_path: Path
) -> None:
    yahoo = Source("yahoo", ETF_DE=daily(SPIKE))
    fetcher(yahoo, folder=tmp_path, threshold=before).get(ETF)
    warm = fetcher(yahoo, folder=tmp_path, threshold=after)
    cold = fetcher(Source("yahoo", ETF_DE=daily(SPIKE)), threshold=after)
    for source in (warm, cold):
        assert prices(source) == prices(source) == expected
    assert len(yahoo.calls) == 1  # the raw series served both settings
    # said by a warm run too, and once however often the series is read
    assert list(warm.diagnostics) == list(cold.diagnostics)
    assert len(warm.diagnostics) == (expected == FLAT)


def test_what_a_caller_does_to_a_series_stays_with_the_caller() -> None:
    source = fetcher(Source("yahoo", ETF_DE=daily(SPIKE)))
    for _ in range(2):
        found = source.fetch(ETF)
        assert found is not None and found.series.tolist() == FLAT
        found.series.iloc[:] = 0.0


def test_an_empty_answer_is_not_kept_on_disk(tmp_path: Path) -> None:
    class Empty(Source):
        def fetch(
            self, symbol: str, period: Period = "max", interval: Interval = "1d"
        ) -> PriceSeries | None:
            self.calls.append((symbol, period, interval))
            return PriceSeries(daily([]), symbol, self.name, None, "EUR")

    empty = Empty("yahoo")
    source = fetcher(empty, folder=tmp_path)
    assert prices(source) is None and prices(source) is None
    assert len(empty.calls) == 1 and not list(tmp_path.iterdir())


@pytest.mark.parametrize("written", [2, 3])
def test_a_yahoo_entry_of_an_older_format_is_fetched_again(written: int, tmp_path: Path) -> None:
    yahoo = Source("yahoo", ETF_DE=daily(SPIKE))
    run: Callable[[], SeriesFetcher] = lambda: fetcher(yahoo, folder=tmp_path)  # noqa: E731
    run().get(ETF)
    (sidecar,) = tmp_path.glob("*.json")
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    sidecar.write_text(json.dumps({**meta, "format": written}), encoding="utf-8")
    run().get(ETF)
    assert len(yahoo.calls) == 2
    run().get(ETF)
    assert len(yahoo.calls) == 2
