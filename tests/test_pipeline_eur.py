"""Every price series reaches the analyses in euro, converted once, where it
is fetched (``SeriesFetcher.get_eur``).

The fakes below serve a dollar market (``ACWI``), a EUR/USD rate that moves,
and funds built from them: a euro fund that is the market converted to euro,
served by justETF, and a dollar fund that is the market itself, on Yahoo.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from portfolio_xray.config.models import AppConfig, InstrumentConfig
from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.instruments.exchanges import suffix_currency
from portfolio_xray.pipeline import (
    _beta_series,
    _last_close,
    _run_factors,
    _stress_candidates,
    eur_converter,
)
from portfolio_xray.prices.base import Interval, Period, PriceSeries
from portfolio_xray.prices.fx import series_currency
from portfolio_xray.prices.panel import SeriesFetcher
from portfolio_xray.prices.splice import build_extended_panel
from portfolio_xray.risk.stress import estimate_betas
from portfolio_xray.testing.fakes import cut_period, resample_like_yahoo

_DAYS = pd.bdate_range("2020-01-01", "2026-12-18")
_RNG = np.random.default_rng(7)


def _walk(start: float, daily_vol: float) -> pd.Series:
    steps = _RNG.normal(0.0, daily_vol, len(_DAYS))
    return pd.Series(start * np.exp(np.cumsum(steps)), index=_DAYS)


def _log_returns(series: pd.Series) -> np.ndarray:
    values = series.to_numpy()
    return np.concatenate([[0.0], np.diff(np.log(values))])


def _level(start: float, log_returns: np.ndarray) -> pd.Series:
    return pd.Series(start * np.exp(np.cumsum(log_returns)), index=_DAYS)


ACWI = _walk(100.0, 0.011)
SMALL_CAPS = _walk(50.0, 0.013)
#: USD per EUR: a third of the market's daily move plus noise of its own, as
#: the euro tends to rise against the dollar when markets do
EURUSD = _level(1.10, 0.3 * _log_returns(ACWI) + _RNG.normal(0.0, 0.004, len(_DAYS)))
#: A rate that follows small caps against the market: it would pass for a
#: Size exposure if the fund were in euro and the factors in dollars
EURUSD_SIZE = _level(1.10, 0.5 * (_log_returns(SMALL_CAPS) - _log_returns(ACWI)))
FUND_EUR = ACWI / EURUSD  # the market, bought in euro
ISIN_EUR = "IE00BK5BQT80"
ISIN_USD = "IE0000000001"


class _Provider:
    """A price source over fixed daily series, cut and resampled like Yahoo."""

    def __init__(
        self,
        name: str,
        series: dict[str, pd.Series],
        alternatives: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self.diagnostics = Diagnostics()
        self.series = series
        self.alternatives = alternatives or {}

    def fetch(
        self, symbol: str, period: Period = "max", interval: Interval = "1d"
    ) -> PriceSeries | None:
        used = self.alternatives.get(symbol, symbol)
        daily = self.series.get(used)
        if daily is None:
            return None
        bars = resample_like_yahoo(cut_period(daily, period), interval)
        if self.name == "justetf":
            return PriceSeries(bars, symbol, "justetf", currency="EUR")
        resolved = used if used != symbol else None
        return PriceSeries(bars, symbol, "yahoo", resolved, suffix_currency(used))


def _rate(interval: Interval, daily: pd.Series = EURUSD) -> pd.Series:
    return resample_like_yahoo(daily, interval)


def _fetcher(
    yahoo: dict[str, pd.Series],
    justetf: dict[str, pd.Series] | None = None,
    alternatives: dict[str, str] | None = None,
    overrides: dict[str, str] | None = None,
    convert: bool = True,
    eurusd: pd.Series = EURUSD,
) -> SeriesFetcher:
    def rate(interval: Interval) -> pd.Series:
        return _rate(interval, eurusd)

    return SeriesFetcher(
        sources=("justetf", "yahoo"),
        yahoo=_Provider("yahoo", yahoo, alternatives),
        justetf=_Provider("justetf", justetf or {}),
        isin_by_ticker={"VWCE.DE": ISIN_EUR, "VWRD": ISIN_EUR, "FUND": ISIN_USD},
        spike_threshold=None,
        to_eur=eur_converter(rate, overrides, Diagnostics()) if convert else None,
    )


def _in_eur(series: pd.Series, interval: Interval = "1d") -> pd.Series:
    rate = _rate(interval).reindex(series.index)
    return series / rate


# ------------------------------------------------------ currency of a series
def test_a_justetf_series_is_in_euro_whatever_the_ticker() -> None:
    found = PriceSeries(ACWI, "VWRD", "justetf", currency="EUR")
    assert series_currency(found) == "EUR"


def test_a_yahoo_alternative_listing_counts_in_its_own_currency() -> None:
    # asked for the Milan listing, served the dollar one
    served_usd = PriceSeries(ACWI, "VWRD.MI", "yahoo", resolved_symbol="VWRD")
    assert series_currency(served_usd) == "USD"
    # asked for the dollar listing, served the euro one
    served_eur = PriceSeries(ACWI, "VWRD", "yahoo", resolved_symbol="VWCE.DE")
    assert series_currency(served_eur) == "EUR"
    # an override is about the listing that was served
    assert series_currency(served_usd, {"VWRD": "EUR"}) == "EUR"
    assert series_currency(served_usd, {"VWRD.MI": "EUR"}) == "USD"


# ----------------------------------------------------- one conversion, once
def test_a_dollar_series_is_converted_where_it_is_fetched() -> None:
    fetcher = _fetcher({"SPY": ACWI})
    got = fetcher.get_eur("SPY", "max", "1d")
    assert got is not None
    pd.testing.assert_series_equal(got, _in_eur(ACWI), check_names=False, check_freq=False)
    # the cache keeps what was fetched
    raw = fetcher.get("SPY", "max", "1d")
    assert raw is not None and raw.iloc[-1] == pytest.approx(ACWI.iloc[-1])


def test_a_justetf_series_is_not_converted_twice() -> None:
    # a suffix-less ticker (read as dollars) served by justETF, already in euro
    fetcher = _fetcher({"VWRD": ACWI}, justetf={ISIN_EUR: FUND_EUR})
    got = fetcher.get_eur("VWRD", "max", "1d")
    assert got is not None
    np.testing.assert_allclose(got.to_numpy(), FUND_EUR.to_numpy())


def test_an_alternative_listing_is_converted_from_its_currency() -> None:
    fetcher = _fetcher({"VWRD": ACWI}, alternatives={"VWRD.MI": "VWRD"})
    got = fetcher.get_eur("VWRD.MI", "max", "1d")
    assert got is not None
    np.testing.assert_allclose(got.to_numpy(), _in_eur(ACWI).to_numpy())


def test_the_own_series_of_a_dollar_fund_enters_the_panel_in_euro() -> None:
    """The fund's own history, long enough not to be extended, used to enter
    covariance, drawdown and Monte Carlo as quoted."""
    fetcher = _fetcher({"FUND": ACWI, "URTH": ACWI})
    panel, sources = build_extended_panel(
        ["FUND"], fetcher.get_eur, {"FUND": "URTH"}, {}, "1d", min_months_direct=12
    )
    assert sources == {"FUND": "direct"} and panel is not None
    np.testing.assert_allclose(panel["FUND"].to_numpy(), _in_eur(ACWI).to_numpy())


def test_the_own_series_of_a_spliced_dollar_fund_is_in_euro() -> None:
    young = ACWI[ACWI.index >= "2025-01-01"]
    fetcher = _fetcher({"FUND": young, "URTH": ACWI})
    panel, sources = build_extended_panel(
        ["FUND"], fetcher.get_eur, {"FUND": "URTH"}, {}, "1d", min_months_direct=24
    )
    assert sources == {"FUND": "extended:URTH"} and panel is not None
    returns = panel["FUND"].pct_change().dropna()
    expected = _in_eur(ACWI).pct_change().dropna()
    np.testing.assert_allclose(returns.to_numpy(), expected.reindex(returns.index).to_numpy())


def test_last_close_and_stress_replay_are_in_euro() -> None:
    fetcher = _fetcher({"FUND": ACWI, "URTH": ACWI}, justetf={ISIN_EUR: FUND_EUR})
    assert _last_close(fetcher, "FUND") == pytest.approx(_in_eur(ACWI).iloc[-1])
    assert _last_close(fetcher, "VWCE.DE") == pytest.approx(FUND_EUR.iloc[-1])
    candidates = dict(_stress_candidates("FUND", fetcher, "URTH", None))
    for series in candidates.values():
        assert series is not None
        assert series.iloc[-1] == pytest.approx(_in_eur(ACWI).iloc[-1])
    assert dict(_stress_candidates("MISSING", fetcher, None, None))["direct"] is None


# ------------------------------------------------------------------- betas
def _stress_beta(fetcher: SeriesFetcher, ticker: str) -> float:
    market, proxies, fallbacks = _beta_series(fetcher, "ACWI", [ticker], {}, {})
    return estimate_betas([ticker], market, proxies, fallbacks, {})[ticker]


def test_a_fund_identical_to_the_market_has_beta_one_in_euro_and_in_dollars() -> None:
    fetcher = _fetcher({"ACWI": ACWI, "FUND": ACWI}, justetf={ISIN_EUR: FUND_EUR})
    assert _stress_beta(fetcher, "VWCE.DE") == pytest.approx(1.0, abs=1e-3)  # euro
    assert _stress_beta(fetcher, "FUND") == pytest.approx(1.0, abs=1e-3)  # dollars


def test_without_the_conversion_the_exchange_rate_lowers_the_beta() -> None:
    """What the stress test measured before: euro fund on a dollar market."""
    fetcher = _fetcher({"ACWI": ACWI}, justetf={ISIN_EUR: FUND_EUR}, convert=False)
    assert _stress_beta(fetcher, "VWCE.DE") == pytest.approx(0.7, abs=0.05)


def _size_beta(convert: bool) -> float:
    fund = ACWI / EURUSD_SIZE
    fetcher = _fetcher(
        {"ACWI": ACWI, "IWM": SMALL_CAPS},
        justetf={ISIN_EUR: fund},
        convert=convert,
        eurusd=EURUSD_SIZE,
    )
    config = AppConfig(instruments={ISIN_EUR: InstrumentConfig(ticker="VWCE.DE")})
    factors = config.model.factors.model_copy(
        update={"proxies": {"Size": "IWM"}, "market_proxy": "ACWI"}
    )
    config = config.model_copy(
        update={"model": config.model.model_copy(update={"factors": factors})}
    )
    tickers = ["VWCE.DE"]
    return _run_factors(config, fetcher, tickers, {"VWCE.DE": ISIN_EUR}, {"VWCE.DE": 1.0}, set())[
        "Size"
    ]


def test_factor_betas_of_a_fund_identical_to_the_market_are_zero() -> None:
    assert _size_beta(convert=True) == pytest.approx(0.0, abs=1e-3)
    # read as quoted, the exchange rate passed for a negative Size exposure
    assert _size_beta(convert=False) == pytest.approx(-0.5, abs=0.05)


def test_factor_betas_read_the_proxy_in_euro_when_the_fund_has_no_series() -> None:
    fetcher = _fetcher({"ACWI": ACWI, "IWM": SMALL_CAPS}, eurusd=EURUSD_SIZE)
    config = AppConfig(instruments={ISIN_USD: InstrumentConfig(ticker="FUND", proxy="ACWI")})
    factors = config.model.factors.model_copy(
        update={"proxies": {"Size": "IWM"}, "market_proxy": "ACWI"}
    )
    config = config.model_copy(
        update={"model": config.model.model_copy(update={"factors": factors})}
    )
    betas = _run_factors(config, fetcher, ["FUND"], {"FUND": ISIN_USD}, {"FUND": 1.0}, set())
    # the proxy is the market itself: in euro, like the factors, it has no Size exposure
    assert betas["Size"] == pytest.approx(0.0, abs=1e-3)
