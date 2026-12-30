"""An analysis dated in the past knows no later price or exchange rate, and the
disk cache of the prices serves any analysis date."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from insidefolio.config.models import AppConfig
from insidefolio.diagnostics import Diagnostics
from insidefolio.pipeline import _build_sources
from insidefolio.prices.base import Interval, Period
from insidefolio.prices.panel import SeriesFetcher
from insidefolio.testing.fakes import FakeHttp, FakeYahoo, activate, justetf_routes
from insidefolio.testing.synthetic import SeriesSpec, SyntheticMarket
from tests import quick

THEN = date(2025, 5, 14)  # the middle of a week and of a month
ASKED: list[tuple[Period, Interval]] = [
    ("max", "1d"),
    ("1y", "1d"),
    ("5d", "1d"),
    ("3y", "1wk"),
    ("5y", "1wk"),
    ("max", "1mo"),
]
PRICES = {
    quick.FUND_TICKER: quick.walk(1),
    quick.STOCK_TICKER: quick.walk(2),
    "EURUSD=X": quick.walk(3, last=1.15),
    "EURGBP=X": quick.walk(4, last=0.85),
}


def _until(day: date) -> dict[str, pd.Series]:
    return {t: s[s.index <= pd.Timestamp(day)] for t, s in PRICES.items()}


def _sources(cfg: AppConfig, as_of: date) -> SeriesFetcher:
    isins = {quick.FUND_TICKER: quick.FUND, quick.STOCK_TICKER: quick.STOCK}
    return _build_sources(cfg, list(isins), isins, as_of, Diagnostics())


@pytest.mark.parametrize("currency", ["EUR", "USD", "GBp"])
@pytest.mark.parametrize("ticker", [quick.FUND_TICKER, quick.STOCK_TICKER])
def test_later_prices_and_rates_change_nothing(ticker: str, currency: str, tmp_path: Path) -> None:
    cfg = quick.config(tmp_path)
    declared = {ticker: currency}
    for period, interval in ASKED:
        with activate(quick.yahoo(PRICES, declared), FakeHttp()):
            now = _sources(cfg, THEN).get_eur(ticker, period, interval)
        with activate(quick.yahoo(_until(THEN), declared), FakeHttp()):
            fetcher = _sources(cfg, THEN)
            fetcher.last_day = None  # as asked on the day itself
            then = fetcher.get_eur(ticker, period, interval)
        assert now is not None and then is not None and len(now) > 2
        if period == "5d":  # the slack of a period in days differs, not its prices
            now = now[now.index.isin(then.index)]
        pd.testing.assert_series_equal(now, then, check_freq=False, check_names=False)


def test_an_analysis_of_today_is_not_cut(tmp_path: Path) -> None:
    with activate(quick.yahoo(PRICES), FakeHttp()):
        fetcher = _sources(quick.config(tmp_path), date.today())
        found = fetcher.get_eur(quick.STOCK_TICKER)
    assert fetcher.last_day is None
    assert found is not None and found.index[-1].date() == quick.END


def test_the_whole_analysis_stops_at_its_date(tmp_path: Path) -> None:
    last = float(PRICES[quick.STOCK_TICKER][: pd.Timestamp(THEN)].iloc[-1])
    path = quick.write(
        tmp_path,
        quick.line(quick.FUND, 6000.0, 60, 90.0),
        quick.line(quick.STOCK, None, 40, 90.0),  # valued from the market
    )
    result = quick.analyse(path, quick.config(tmp_path), quick.yahoo(quick.series()), THEN)
    assert result.values[quick.STOCK_TICKER] == pytest.approx(40 * last, abs=0.01)
    assert result.portfolio_value.index[-1].date() == THEN
    assert result.full_history is not None and result.full_history.end == THEN


# --------------------------------------------------------------- disk cache
def _cached(tmp_path: Path, **sources: object) -> AppConfig:
    return quick.config(tmp_path, sources={"price_cache_dir": str(tmp_path / "prices"), **sources})


def test_the_disk_cache_saves_the_second_download(tmp_path: Path) -> None:
    cfg = _cached(tmp_path)
    alternative = {quick.FUND_TICKER: PRICES[quick.FUND_TICKER]}
    fetchers = []
    for source in (first := quick.yahoo(alternative), second := quick.yahoo(alternative)):
        with activate(source, FakeHttp()):
            fetchers.append(_sources(cfg, date.today()))
            fetchers[-1].get_eur(quick.FUND_TICKER)
    assert first.calls and not second.calls
    assert list((tmp_path / "prices").glob("*.csv"))
    # where the prices come from is known in the second run too
    sources = [f.price_source_by_ticker for f in fetchers]
    assert sources[0] == sources[1] == {quick.FUND_TICKER: f"Yahoo ({quick.FUND_TICKER})"}


def test_a_past_analysis_leaves_the_whole_series_in_the_cache(tmp_path: Path) -> None:
    market = SyntheticMarket(end=quick.END)
    market.register(SeriesSpec(quick.FUND, date(2015, 1, 2)))
    cfg = _cached(tmp_path, etf_price_sources=["justetf"])
    ends = []
    for as_of in (THEN, date.today()):
        http = FakeHttp()
        justetf_routes(http, market)
        with activate(FakeYahoo(market), http):
            found = _sources(cfg, as_of).get_eur(quick.FUND_TICKER)
        assert found is not None
        ends.append(found.index[-1].date())
    assert ends == [THEN, quick.END]


def test_a_cached_series_of_a_source_no_longer_used_is_asked_again(tmp_path: Path) -> None:
    market = SyntheticMarket(end=quick.END)
    market.register(SeriesSpec(quick.FUND, date(2015, 1, 2)))
    http = FakeHttp()
    justetf_routes(http, market)
    source = quick.yahoo(PRICES)
    with activate(source, http):
        _sources(_cached(tmp_path, etf_price_sources=["justetf"]), date.today()).get_eur(
            quick.FUND_TICKER
        )
        assert not source.calls
        fetcher = _sources(_cached(tmp_path), date.today())
        fetcher.get_eur(quick.FUND_TICKER)
    assert fetcher.price_source_by_ticker[quick.FUND_TICKER].startswith("Yahoo")


def test_a_cached_listing_follows_the_configured_alternatives(tmp_path: Path) -> None:
    # the fund has no price of its own: each configuration names another listing
    prices = {"XXX.MI": quick.walk(5, last=50.0), "YYY.MI": quick.walk(6, last=30.0)}

    def last(alternative: str) -> tuple[float, int]:
        cfg = _cached(tmp_path)
        fund = cfg.instruments[quick.FUND].model_copy(update={"ticker_alternatives": [alternative]})
        cfg = cfg.model_copy(update={"instruments": {**cfg.instruments, quick.FUND: fund}})
        with activate(source := quick.yahoo(prices), FakeHttp()):
            found = _sources(cfg, date.today()).get_eur(quick.FUND_TICKER)
        assert found is not None
        return float(found.iloc[-1]), len(source.calls)

    assert last("XXX.MI")[0] == pytest.approx(50.0)
    assert last("YYY.MI")[0] == pytest.approx(30.0)
    assert last("XXX.MI") == (pytest.approx(50.0), 0)  # still there, not asked again


def test_a_stock_does_not_read_the_listing_cached_for_a_fund(tmp_path: Path) -> None:
    # the same symbol on another exchange is the same fund, but maybe another company
    ticker, elsewhere = "ABC.MI", "ABC.DE"

    def found(security_type: str | None) -> pd.Series | None:
        cfg = _cached(tmp_path)
        instrument = cfg.instruments[quick.STOCK].model_copy(
            update={"ticker": ticker, "security_type": security_type}
        )
        cfg = cfg.model_copy(update={"instruments": {quick.STOCK: instrument}})
        with activate(quick.yahoo({elsewhere: quick.walk(7)}), FakeHttp()):
            isins = {ticker: quick.STOCK}
            sources = _build_sources(cfg, [ticker], isins, date.today(), Diagnostics())
            return sources.get_eur(ticker)

    assert found(None) is not None
    assert found("common_stock") is None
