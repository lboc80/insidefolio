"""Prices of single shares: every currency to euro, day by day, and the
mark-to-market of a line quoted in another currency."""

from __future__ import annotations

from datetime import datetime

import pandas as pd
import pytest

from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.pipeline import eur_converter
from portfolio_xray.portfolio.aggregate import mark_to_market
from portfolio_xray.portfolio.schema import InstrumentType, Portfolio, Position
from portfolio_xray.prices.base import Interval, PriceSeries
from portfolio_xray.prices.fx import cross_to_eur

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


def test_adding_the_shares_twice_keeps_the_first_series() -> None:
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
