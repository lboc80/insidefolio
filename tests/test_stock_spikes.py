"""A stock's big day that reverts can be real: only a plain scale error (a
price quoted x100, pence for pounds) is repaired; funds keep the spike filter."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.pipeline import _last_price_in_eur
from portfolio_xray.prices.base import Interval, Period, PriceSeries
from portfolio_xray.prices.cache import SeriesCache
from portfolio_xray.prices.cleaning import fix_scale_errors
from portfolio_xray.prices.panel import SeriesFetcher
from portfolio_xray.report.i18n import Translator
from portfolio_xray.testing.fakes import resample_like_yahoo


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


# ------------------------------------------------ a real collapse is not an error
def scale(prices: list[float] | np.ndarray) -> tuple[pd.Series, Diagnostics]:
    d = Diagnostics()
    return fix_scale_errors(daily(prices), "X", diagnostics=d), d


@pytest.mark.parametrize("after", [2.0, 1.0])
def test_a_collapse_is_kept_with_a_warning(after: float) -> None:
    # no way back: a bankruptcy, even when it is -99 % to the cent
    prices = [100.0] * 40 + [after] * 4
    out, d = scale(prices)
    assert list(out) == prices
    assert d.codes() == ["scale_jump_kept"] and d[0].severity == "warning"
    assert d[0].context["date"] == "2024-08-26"


def test_the_last_price_of_a_collapsed_stock_is_the_quoted_one() -> None:
    found = PriceSeries(daily([100.0] * 40 + [2.0] * 4), "X.DE", "yahoo", None, "EUR")

    class Yahoo(Served):
        def fetch(self, symbol: str, period: Period = "max", interval: Interval = "1d"):  # type: ignore[no-untyped-def]
            return found

    source = SeriesFetcher(("yahoo",), yahoo=Yahoo({}), stocks={"X.DE"})
    quote = _last_price_in_eur(source, "X.DE", None)
    assert quote is not None and quote.eur == 2.0


def test_a_jump_up_never_moves_the_last_price() -> None:
    # an unadjusted 1:100 reverse split after a long history
    out, _ = scale([1.0] * 40 + [100.0] * 4)
    np.testing.assert_allclose(out, 100.0)


def test_a_collapse_and_a_rebound_far_from_100_are_kept() -> None:
    prices = [100.0] * 30 + [2.0] * 5 + [100.0] * 10
    out, d = scale(prices)
    assert list(out) == prices and set(d.codes()) == {"scale_jump_kept"}


def test_a_scale_error_that_ends_on_a_crash_day_is_kept() -> None:
    # 10 to 800 is not a hundred: the stretch does not join what follows
    prices = [1000.0] * 30 + [10.0] * 3 + [800.0] * 10
    out, d = scale(prices)
    assert list(out) == prices and set(d.codes()) == {"scale_jump_kept"}


# (prices as served, prices expected)
SEQUENCES = {
    "a real crash, then one day x100": (
        [100.0] * 40 + [2.0] * 60 + [200.0] + [2.0] * 20,
        [100.0] * 40 + [2.0] * 81,
    ),
    "a real crash of 99 %, then one day x100": (
        [100.0] * 40 + [1.0] * 60 + [100.0] + [1.0] * 20,
        [100.0] * 40 + [1.0] * 81,
    ),
    "one day /100, then a real crash": (
        [100.0] * 40 + [1.0] + [100.0] * 60 + [2.0] * 20,
        [100.0] * 101 + [2.0] * 20,
    ),
    "one day x100, then a real crash of 99 %": (
        [100.0] * 40 + [10000.0] + [100.0] * 60 + [1.0] * 20,
        [100.0] * 101 + [1.0] * 20,
    ),
    "a rebound that is not a hundred, then one day x100": (
        [2.0] * 40 + [100.0] * 60 + [10000.0] + [100.0] * 20,
        [2.0] * 40 + [100.0] * 81,
    ),
    "two errors": (
        [100.0] * 20 + [1.0] * 3 + [100.0] * 20 + [10000.0] * 2 + [100.0] * 20,
        [100.0] * 65,
    ),
    "an error within an error": (
        [100.0] * 20 + [1.0] * 30 + [100.0] * 5 + [1.0] * 30 + [100.0] * 20,
        [100.0] * 105,
    ),
    "the wrong day is the day of the crash": (
        [100.0] * 40 + [10000.0] + [2.0] * 60,
        [100.0] * 40 + [10000.0] + [2.0] * 60,
    ),
    "a crash, then a reverse split": (
        [100.0] * 40 + [2.0] * 60 + [200.0] * 20,
        [100.0] * 40 + [2.0] * 60 + [200.0] * 20,
    ),
}


@pytest.mark.parametrize("name", SEQUENCES)
def test_independent_jumps_are_not_paired(name: str) -> None:
    served, expected = SEQUENCES[name]
    out, d = scale(served)
    np.testing.assert_allclose(out, expected)
    assert d and all(x.severity == "warning" for x in d)  # never in silence


@pytest.mark.parametrize("name", SEQUENCES)
def test_the_last_price_is_always_the_quoted_one(name: str) -> None:
    served, _ = SEQUENCES[name]
    for n in range(2, len(served) + 1):
        out, _ = scale(served[:n])
        assert out.iloc[-1] == served[n - 1]


def test_a_kept_jump_is_said_once_whatever_the_intervals_asked() -> None:
    source = fetcher({"X.DE"}, X_DE=daily([100.0] * 40 + [2.0] * 4))
    source.get("X.DE", "max", "1d")
    source.get("X.DE", "5y", "1wk")
    assert source.diagnostics.codes() == ["scale_jump_kept"]
    note = source.diagnostics[0]
    assert "X.DE" in Translator("it").diagnostic(note) != note.message


class Bars(Served):
    """Daily prices in pence, also served as weekly and monthly bars."""

    def fetch(self, symbol: str, period: Period = "max", interval: Interval = "1d") -> PriceSeries:
        bars = resample_like_yahoo(self.series[symbol], interval)
        return PriceSeries(bars, symbol, "yahoo", None, "GBp")


@pytest.mark.parametrize("interval", ["1d", "1wk", "1mo"])
def test_a_collapse_of_two_days_is_not_an_error_in_any_bar(interval: Interval) -> None:
    # 100 -> 10 -> 1: no daily jump is near 100, a weekly one is exactly 100
    prices = daily([100.0] * 60 + [10.0] + [1.0] * 30, start="2025-01-06")
    source = SeriesFetcher(("yahoo",), yahoo=Bars({"X.L": prices}), stocks={"X.L"})
    got = source.get("X.L", "5y", interval)
    assert got is not None and got.iloc[-1] == 1.0
    assert not source.diagnostics


@pytest.mark.parametrize("interval", ["1d", "1wk", "1mo"])
def test_the_bars_follow_the_repair_of_the_daily_prices(interval: Interval) -> None:
    # a real crash, then the last days of a month quoted x100
    prices = daily([100.0] * 30 + [2.0] * 90, start="2025-01-06")
    expected = resample_like_yahoo(prices, interval)
    served = prices.copy()
    served.loc["2025-04-24":"2025-04-30"] *= 100.0  # type: ignore[misc]
    source = SeriesFetcher(("yahoo",), yahoo=Bars({"X.L": served}), stocks={"X.L"})
    got = source.get("X.L", "5y", interval)
    assert got is not None
    np.testing.assert_allclose(got, expected)
    assert sorted(source.diagnostics.codes()) == ["scale_errors_fixed", "scale_jump_kept"]


@pytest.mark.parametrize("interval", ["1d", "1wk", "1mo"])
def test_a_series_read_from_the_disk_cache_is_on_the_same_scale(
    interval: Interval, tmp_path: Path
) -> None:
    prices = daily([100.0] * 60 + [1.0] * 30 + [100.0] * 5, start="2025-01-06")
    served = Bars({"X.L": prices})

    def fetcher() -> SeriesFetcher:
        cache = SeriesCache(tmp_path)
        return SeriesFetcher(("yahoo",), yahoo=served, stocks={"X.L"}, cache=cache)

    cold = fetcher()
    cold.get("X.L", "max", "1d")
    warm = fetcher()
    daily_again = warm.get("X.L", "max", "1d")
    bars = warm.get("X.L", "5y", interval)
    assert daily_again is not None and bars is not None
    np.testing.assert_allclose(daily_again, 100.0)
    np.testing.assert_allclose(bars, 100.0)
    assert warm.diagnostics.codes() == cold.diagnostics.codes() == ["scale_errors_fixed"]
