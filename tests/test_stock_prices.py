"""Prices of single stocks: every currency to euro, day by day, and the
mark-to-market of a line quoted in another currency."""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.pipeline import _last_close, eur_converter
from portfolio_xray.portfolio.aggregate import mark_to_market
from portfolio_xray.portfolio.schema import InstrumentType, Portfolio, Position
from portfolio_xray.prices.base import Interval, PriceSeries
from portfolio_xray.prices.fx import cross_to_eur
from portfolio_xray.prices.panel import SeriesFetcher, ToEur

DAYS = pd.bdate_range("2024-01-01", periods=4)
PRICES = pd.Series([100.0, 110.0, 120.0, 130.0], index=DAYS, name="X")
#: units of the currency per euro, a different one every day
RATE = pd.Series([0.90, 0.95, 1.00, 1.05], index=DAYS)


def _yahoo(symbol: str, currency: str | None) -> PriceSeries:
    return PriceSeries(PRICES.copy(), symbol=symbol, source="yahoo", currency=currency)


def test_a_franc_series_is_divided_day_by_day() -> None:
    out = cross_to_eur(PRICES, "NESN.SW", "CHF", RATE)
    pd.testing.assert_series_equal(out, PRICES / RATE.to_numpy(), check_names=False)


def test_pence_become_pounds_before_the_rate() -> None:
    out = cross_to_eur(PRICES, "BP.L", "GBp", RATE)
    expected = PRICES / 100.0 / RATE.to_numpy()
    pd.testing.assert_series_equal(out, expected, check_names=False)


def test_days_before_the_first_rate_are_dropped_not_guessed() -> None:
    late = RATE.iloc[2:]
    d = Diagnostics()
    out = cross_to_eur(PRICES, "NESN.SW", "CHF", late, d)
    assert list(out.index) == list(DAYS[2:])
    assert out.iloc[0] == pytest.approx(120.0 / 1.00)
    note = next(x for x in d if x.code == "fx_history_truncated")
    assert note.context["start"] == "2024-01-03" and note.severity == "info"


def test_a_euro_series_needs_no_rate() -> None:
    assert cross_to_eur(PRICES, "ENI.MI", "EUR", None) is PRICES


def test_adding_the_stocks_twice_keeps_the_first_series() -> None:
    from portfolio_xray.testing.scenario import reference_scenario
    from portfolio_xray.testing.stocks import add_stocks

    yahoo = reference_scenario().yahoo
    add_stocks(yahoo, ["eni"])
    first = yahoo.daily("ENI.MI")
    add_stocks(yahoo, ["eni"])
    pd.testing.assert_series_equal(yahoo.daily("ENI.MI"), first)


def test_a_missing_rate_leaves_the_series_with_a_warning() -> None:
    d = Diagnostics()
    seen: set[str] = set()
    out = cross_to_eur(PRICES, "7203.T", "JPY", None, d, seen)
    cross_to_eur(PRICES, "7203.T", "JPY", None, d, seen)
    assert out is PRICES
    assert d.codes() == ["fx_rate_missing"]  # once per ticker
    assert d[0].severity == "warning"


def test_the_converter_asks_each_rate_once_and_keeps_the_dollar_path() -> None:
    asked: list[tuple[str, Interval]] = []

    def cross(currency: str, interval: Interval) -> pd.Series:
        asked.append((currency, interval))
        return RATE

    def usd(interval: Interval) -> pd.Series:
        return pd.Series(2.0, index=DAYS)

    convert = eur_converter(usd, None, Diagnostics(), cross_rate=cross)
    franc = convert(_yahoo("NESN.SW", "CHF"), "1d")
    convert(_yahoo("NOVN.SW", "CHF"), "1d")
    pence = convert(_yahoo("BP.L", "GBp"), "1d")
    dollar = convert(_yahoo("AAPL", "USD"), "1d")
    euro = convert(_yahoo("ENI.MI", "EUR"), "1d")
    assert asked == [("CHF", "1d"), ("GBP", "1d")]
    pd.testing.assert_series_equal(franc, PRICES / RATE.to_numpy(), check_names=False)
    pd.testing.assert_series_equal(pence, PRICES / 100 / RATE.to_numpy(), check_names=False)
    pd.testing.assert_series_equal(dollar, PRICES / 2.0, check_names=False)
    pd.testing.assert_series_equal(euro, PRICES, check_names=False)


def test_a_converted_series_is_not_converted_again() -> None:
    # a series in euro after conversion carries the currency it was served in,
    # but get_eur converts once, where it is fetched (see SeriesFetcher)
    convert = eur_converter(lambda i: None, None, Diagnostics(), cross_rate=lambda c, i: RATE)
    once = convert(_yahoo("NESN.SW", "CHF"), "1d")
    assert once.iloc[0] == pytest.approx(100.0 / 0.90)


# ------------------------------------------------------------ mark-to-market
def _line(isin: str, currency: str, price: float, quantity: float, value: float) -> Position:
    return Position(
        isin=isin,
        name=isin,
        quantity=quantity,
        value=value,
        price=price,
        currency=currency,
        instrument_type=InstrumentType.STOCK,
    )


@pytest.mark.parametrize(
    ("currency", "price"),
    [("GBP", 420.0), ("JPY", 2800.0), ("USD", 210.0)],
)
def test_a_line_in_another_currency_is_marked_to_the_market_price_in_euro(
    currency: str, price: float
) -> None:
    # the file gives the price in the listing's currency and the value in euro
    line = _line("GB0000000001", currency, price, 100.0, 4900.0)
    portfolio = Portfolio.from_positions([line], extraction_date=datetime(2025, 6, 30))
    d = Diagnostics()
    values = mark_to_market(portfolio, {line.isin: 50.0}, d)
    assert values == {line.isin: 5000.0}  # 100 x EUR 50, close to the declared 4900
    assert not d.has("market_price_distrusted")


def test_a_line_in_euro_still_compares_with_its_own_price() -> None:
    line = _line("IT0000000015", "EUR", 14.0, 100.0, 1400.0)
    portfolio = Portfolio.from_positions([line], extraction_date=datetime(2025, 6, 30))
    d = Diagnostics()
    assert mark_to_market(portfolio, {line.isin: 20.0}, d) == {line.isin: 1400.0}
    assert d.has("market_price_distrusted")


# ------------------------------------------- a price that cannot be converted
class _Yahoo:
    name = "yahoo"

    def __init__(self, currency: str | None, last: float = 110.0) -> None:
        self.diagnostics = Diagnostics()
        self.found = PriceSeries(
            pd.Series(last, index=DAYS), "STOCK.XX", "yahoo", None, currency=currency
        )

    def fetch(
        self, symbol: str, period: str | None = "max", interval: Interval = "1d"
    ) -> PriceSeries | None:
        return self.found if symbol == "STOCK.XX" else None


def _fetcher(currency: str | None, *, rate: float | None, enabled: bool = True) -> SeriesFetcher:
    known = None if rate is None else pd.Series(rate, index=DAYS)
    convert = eur_converter(
        lambda i: known, None, Diagnostics(), enabled=enabled, cross_rate=lambda c, i: known
    )
    return SeriesFetcher(("yahoo",), yahoo=_Yahoo(currency), stocks={"STOCK.XX"}, to_eur=convert)


@pytest.mark.parametrize("currency", ["USD", "GBP", "GBp", "CHF", "JPY", None])
def test_without_a_rate_the_broker_value_stands(currency: str | None) -> None:
    # 110 in another currency is not EUR 110, though it is within 15 % of EUR 100
    fetcher = _fetcher(currency, rate=None)
    last = _last_close(fetcher, "STOCK.XX")
    assert last is None
    line = _line("US0000000001", "EUR", 100.0, 10.0, 1000.0)
    portfolio = Portfolio.from_positions([line], extraction_date=datetime(2025, 6, 30))
    assert mark_to_market(portfolio, {line.isin: last}, Diagnostics()) == {line.isin: 1000.0}
    # the returns can still be read: the series itself stays, in its currency
    series = fetcher.get_eur("STOCK.XX")
    assert series is not None and series.iloc[-1] == 110.0


@pytest.mark.parametrize(
    ("currency", "expected"),
    [("EUR", 110.0), ("USD", 88.0), ("GBP", 88.0), ("GBp", 0.88), ("CHF", 88.0), ("JPY", 88.0)],
)
@pytest.mark.parametrize("enabled", [True, False])
def test_a_price_used_as_a_value_is_always_in_euro(
    currency: str, expected: float, enabled: bool
) -> None:
    # model.proxies_in_eur: false is about the returns, not about what a stock is worth
    fetcher = _fetcher(currency, rate=1.25, enabled=enabled)
    assert _last_close(fetcher, "STOCK.XX") == pytest.approx(expected)


@pytest.mark.parametrize("currency", ["EUR", "USD", "GBP", "CHF"])
@pytest.mark.parametrize("market", [None, 0.0, 50.0])
@pytest.mark.parametrize(
    ("quantity", "price"),
    [(10.0, 110.0), (300.0, 3.33)],  # at odds with the value, and just rounded
)
def test_a_position_not_updated_to_the_market_keeps_its_value_to_the_cent(
    currency: str, market: float | None, quantity: float, price: float
) -> None:
    line = _line("US0000000001", currency, price, quantity, 1000.0)
    portfolio = Portfolio.from_positions([line], extraction_date=datetime(2025, 6, 30))
    d = Diagnostics()
    assert mark_to_market(portfolio, {line.isin: market}, d) == {line.isin: 1000.0}
    [note] = list(d)
    assert "EUR 1,000.00" in note.message


def test_a_line_without_a_value_falls_back_to_its_price() -> None:
    line = _line("US0000000001", "EUR", 110.0, 10.0, 0.0)
    portfolio = Portfolio.from_positions([line], extraction_date=datetime(2025, 6, 30))
    assert mark_to_market(portfolio, {line.isin: None}, Diagnostics()) == {line.isin: 1100.0}


# ------------------------------------------------- a rate that is not a rate
BAD_RATES = [0.0, -1.1, float("nan"), float("inf"), float("-inf")]
CURRENCIES = ["USD", "GBP", "GBp", "GBX", "CHF", "JPY"]


def _converter(rate: pd.Series | None, d: Diagnostics, enabled: bool = True) -> ToEur:
    return eur_converter(lambda i: rate, None, d, enabled=enabled, cross_rate=lambda c, i: rate)


@pytest.mark.parametrize("day", [1, -1])
@pytest.mark.parametrize("bad", BAD_RATES)
@pytest.mark.parametrize("currency", CURRENCIES)
def test_an_invalid_rate_is_a_day_without_a_rate(currency: str, bad: float, day: int) -> None:
    rate, without = RATE.copy(), RATE.drop(RATE.index[day])
    rate.iloc[day] = bad
    found = _yahoo("X", currency)
    for strict in (False, True):
        got = _converter(rate, Diagnostics())(found, "1d", strict=strict)
        # the last valid rate before that day is used, as on a holiday
        expected = _converter(without, Diagnostics())(found, "1d", strict=strict)
        assert got is not None and expected is not None
        pd.testing.assert_series_equal(got, expected)
        assert len(got) == len(PRICES) and np.isfinite(got).all()


@pytest.mark.parametrize("bad", BAD_RATES)
@pytest.mark.parametrize("currency", CURRENCIES)
def test_a_series_of_invalid_rates_is_a_missing_rate(currency: str, bad: float) -> None:
    d = Diagnostics()
    convert = _converter(pd.Series(bad, index=DAYS), d)
    found = _yahoo("X", currency)
    assert convert(found, "1d", strict=True) is None
    as_quoted = convert(found, "1d")
    assert as_quoted is not None and list(as_quoted) == list(PRICES)
    assert d.codes() == ["fx_missing" if currency == "USD" else "fx_rate_missing"]


@pytest.mark.parametrize("bad", BAD_RATES)
@pytest.mark.parametrize("currency", ["USD", "GBp"])
def test_a_value_ignores_an_invalid_rate_when_the_returns_are_not_converted(
    currency: str, bad: float
) -> None:
    rate = RATE.copy()
    rate.iloc[-1] = bad
    convert = _converter(rate, Diagnostics(), enabled=False)
    value = convert(_yahoo("X", currency), "1d", strict=True)
    assert value is not None
    assert value.iloc[-1] == pytest.approx(130.0 / (100.0 if currency == "GBp" else 1.0))
    returns = convert(_yahoo("X", currency), "1d")
    assert returns is not None and list(returns) == list(PRICES)


@pytest.mark.parametrize("last", [float("inf"), float("nan"), 0.0])
def test_a_last_close_that_is_no_price_is_no_value(last: float) -> None:
    source = SeriesFetcher(("yahoo",), yahoo=_Yahoo("EUR", last), stocks={"STOCK.XX"})
    assert _last_close(source, "STOCK.XX") is None
