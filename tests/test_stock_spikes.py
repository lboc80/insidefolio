"""A stock's big day that reverts can be real: only a plain scale error (a
price quoted x100, pence for pounds) is repaired; funds keep the spike filter."""

from __future__ import annotations

import numpy as np
import pandas as pd

from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.prices.base import Interval, Period, PriceSeries
from portfolio_xray.prices.cleaning import fix_scale_errors
from portfolio_xray.prices.panel import SeriesFetcher


def daily(values: list[float] | np.ndarray, start: str = "2024-07-01") -> pd.Series:
    return pd.Series(values, index=pd.bdate_range(start, periods=len(values)), name="X")


def quiet_walk(n: int = 60, seed: int = 3) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return 1000.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, n)))


def crash_and_rebound() -> pd.Series:
    # -18 % one day, back the next: a real crash day such as 5 August 2024 in Tokyo
    v = quiet_walk()
    v[30] = v[29] * 0.82
    v[31] = v[29] * 1.01
    return daily(v)


def pence_for_pounds() -> pd.Series:
    v = quiet_walk()
    v[40:43] = v[40:43] / 100.0  # three days quoted in pounds, not pence
    return daily(v)


class Served:
    """A Yahoo stand-in that serves fixed series."""

    name = "yahoo"

    def __init__(self, series: dict[str, pd.Series]) -> None:
        self.series = series

    def fetch(self, symbol: str, period: Period = "max", interval: Interval = "1d") -> PriceSeries:
        return PriceSeries(self.series[symbol], symbol, "yahoo", None, "JPY")


def fetcher(stocks: set[str], **series: pd.Series) -> SeriesFetcher:
    served = {k.replace("_", "."): v for k, v in series.items()}
    return SeriesFetcher(("yahoo",), yahoo=Served(served), stocks=stocks)


def test_a_stock_keeps_a_crash_that_reverts_the_next_day() -> None:
    prices = crash_and_rebound()
    got = fetcher({"7203.T"}, **{"7203_T": prices}).get("7203.T")
    assert got is not None
    assert got.equals(prices)


def test_a_fund_still_loses_the_same_spike() -> None:
    prices = crash_and_rebound()
    got = fetcher(set(), **{"EUNL_DE": prices}).get("EUNL.DE")
    assert got is not None
    assert got.iloc[30] == prices.iloc[29]  # unchanged behaviour for funds


def test_a_stock_quoted_x100_for_a_few_days_is_rescaled() -> None:
    prices = pence_for_pounds()
    got = fetcher({"BP.L"}, BP_L=prices).get("BP.L")
    assert got is not None
    expected = prices.copy()
    expected.iloc[40:43] *= 100.0
    np.testing.assert_allclose(got.to_numpy(), expected.to_numpy())


def test_a_scale_error_is_repaired_with_a_note() -> None:
    prices = pence_for_pounds()
    d = Diagnostics()
    out = fix_scale_errors(prices, "BP.L", diagnostics=d)
    assert out.iloc[41] == prices.iloc[41] * 100.0
    assert d.codes() == ["scale_errors_fixed"] and d[0].context["count"] == 3


def test_the_scale_of_most_of_the_history_wins() -> None:
    # quoted in pounds for the first ten days, in pence afterwards
    v = quiet_walk()
    v[:10] = v[:10] / 100.0
    out = fix_scale_errors(daily(v), "BP.L")
    np.testing.assert_allclose(out.to_numpy()[:10], v[:10] * 100.0)
    np.testing.assert_allclose(out.to_numpy()[10:], v[10:])


def test_a_real_move_is_not_a_scale_error() -> None:
    prices = crash_and_rebound()
    d = Diagnostics()
    assert fix_scale_errors(prices, "7203.T", diagnostics=d) is prices
    assert d.codes() == []
