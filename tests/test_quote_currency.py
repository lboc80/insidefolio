"""The currency a Yahoo price is quoted in: the one Yahoo declares for the
listing actually served, the exchange suffix only as a fallback, and no
conversion with a warning when neither is EUR or USD or it is unknown."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest import mock

import pandas as pd
import pytest
import yfinance

from portfolio_xray.diagnostics import Diagnostic, Diagnostics
from portfolio_xray.instruments.exchanges import suffix_currency
from portfolio_xray.pipeline import eur_converter
from portfolio_xray.prices.base import Interval, PriceSeries
from portfolio_xray.prices.cache import SeriesCache
from portfolio_xray.prices.fx import series_currency
from portfolio_xray.prices.yahoo import YahooProvider
from portfolio_xray.testing.fakes import FakeYahoo, activate
from portfolio_xray.testing.synthetic import SyntheticMarket

INDEX = pd.date_range("2024-01-01", periods=5, freq="D")
PRICES = pd.Series([100.0, 101.0, 102.0, 103.0, 104.0], index=INDEX)
RATE = pd.Series(2.0, index=INDEX)  # 2 USD per EUR: a USD price halves


def _yahoo(symbol: str, currency: str | None, resolved: str | None = None) -> PriceSeries:
    return PriceSeries(PRICES.copy(), symbol, "yahoo", resolved, currency)


def _no_pause(seconds: float) -> None:
    pass


def _note(diag: Diagnostics, code: str) -> Diagnostic | None:
    return next((d for d in diag if d.code == code), None)


def _convert(
    found: PriceSeries, overrides: dict[str, str] | None = None
) -> tuple[Any, Diagnostics]:
    diag = Diagnostics()

    def rate(interval: Interval) -> pd.Series:
        return RATE

    return eur_converter(rate, overrides, diag)(found, "1d"), diag


# ------------------------------------------------------ the suffix fallback
@pytest.mark.parametrize(
    ("ticker", "expected"),
    [
        ("SPY", "USD"),
        ("EUNL.DE", "EUR"),
        ("SWDA.MI", "EUR"),
        ("CHSPI.SW", "CHF"),
        ("VOLV-B.ST", "SEK"),
        ("XIC.TO", "CAD"),
        ("NOVO-B.CO", "DKK"),
        ("EQNR.OL", "NOK"),
        ("NOKIA.HE", "EUR"),
    ],
)
def test_the_suffix_gives_the_currency_of_single_currency_exchanges(
    ticker: str, expected: str
) -> None:
    assert suffix_currency(ticker) == expected


@pytest.mark.parametrize("ticker", ["VUSA.L", "IWDA.L", "XXXX.ZZ"])
def test_the_suffix_does_not_guess_for_london_or_an_unknown_exchange(ticker: str) -> None:
    # London quotes in USD, GBP or pence; an unknown suffix says nothing
    assert suffix_currency(ticker) is None


# ------------------------------------------------- the declared currency
def test_the_currency_yahoo_declares_wins_over_the_suffix() -> None:
    assert series_currency(_yahoo("VUSA.L", "GBP")) == "GBP"
    assert series_currency(_yahoo("IWDA.L", "USD")) == "USD"


def test_pence_are_not_pounds() -> None:
    assert series_currency(_yahoo("VUKE.L", "GBp")) == "GBp"


def test_an_override_wins_over_the_declared_currency() -> None:
    assert series_currency(_yahoo("VUSA.L", "GBP"), {"VUSA.L": "USD"}) == "USD"


def test_the_declared_currency_is_that_of_the_listing_served() -> None:
    # VUSA.MI has no data; Yahoo serves VUSA.L, declared in pounds
    assert series_currency(_yahoo("VUSA.MI", "GBP", resolved="VUSA.L")) == "GBP"


def test_without_a_declared_currency_the_suffix_decides() -> None:
    assert series_currency(_yahoo("SPY", None)) == "USD"
    assert series_currency(_yahoo("VUSA.L", None)) is None


# ------------------------------------------------------------ conversion
def test_a_pound_series_is_not_divided_by_the_dollar_rate() -> None:
    out, diag = _convert(_yahoo("VUSA.L", "GBP"))
    pd.testing.assert_series_equal(out, PRICES)
    note = _note(diag, "fx_unsupported_currency")
    assert note is not None and note.context["ticker"] == "VUSA.L"
    assert note.context["currency"] == "GBP"


def test_a_pence_series_is_left_in_pence_with_its_own_note() -> None:
    out, diag = _convert(_yahoo("VUKE.L", "GBp"))
    pd.testing.assert_series_equal(out, PRICES)
    note = _note(diag, "fx_unsupported_currency")
    assert note is not None and note.context["currency"] == "GBp"


def test_a_series_of_unknown_currency_is_left_as_is_with_a_warning() -> None:
    out, diag = _convert(_yahoo("XXXX.ZZ", None))
    pd.testing.assert_series_equal(out, PRICES)
    note = _note(diag, "fx_unknown_currency")
    assert note is not None and note.severity == "warning"
    assert note.context["ticker"] == "XXXX.ZZ"


def test_every_foreign_ticker_is_named_not_only_the_first() -> None:
    convert_diag = Diagnostics()

    def rate(interval: Interval) -> pd.Series:
        return RATE

    convert = eur_converter(rate, None, convert_diag)
    convert(_yahoo("VUSA.L", "GBP"), "1d")
    convert(_yahoo("VUSA.L", "GBP"), "1wk")
    convert(_yahoo("ISF.L", "GBp"), "1d")
    convert(_yahoo("CSPX.L", "GBP"), "1d")
    named = sorted(
        str(d.context["ticker"]) for d in convert_diag if d.code == "fx_unsupported_currency"
    )
    assert named == ["CSPX.L", "ISF.L", "VUSA.L"]  # once per ticker


def test_a_declared_dollar_series_on_london_is_converted() -> None:
    out, _ = _convert(_yahoo("IWDA.L", "USD"))
    pd.testing.assert_series_equal(out, PRICES / 2.0)


# ------------------------------------------------------- Yahoo metadata
class _Ticker:
    """``yfinance.Ticker`` with only the history metadata."""

    currencies: dict[str, str] = {}
    asked: list[str] = []

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol

    def get_history_metadata(self) -> dict[str, Any]:
        _Ticker.asked.append(self.symbol)
        currency = _Ticker.currencies.get(self.symbol)
        return {} if currency is None else {"currency": currency}


def _market() -> FakeYahoo:
    market = SyntheticMarket(end=date(2024, 1, 5))
    return FakeYahoo(market, extra={"VUSA.L": PRICES, "SPY": PRICES})


def test_the_provider_reads_the_currency_yahoo_declares() -> None:
    _Ticker.currencies = {"VUSA.L": "GBP"}
    _Ticker.asked = []
    provider = YahooProvider(sleep=_no_pause)
    with activate(_market()), mock.patch.object(yfinance, "Ticker", _Ticker):
        first = provider.fetch("VUSA.L")
        again = provider.fetch("VUSA.L", "5y", "1wk")
    assert first is not None and first.currency == "GBP"
    assert again is not None and again.currency == "GBP"
    assert _Ticker.asked == ["VUSA.L"]  # asked once per symbol


def test_without_metadata_the_provider_falls_back_to_the_suffix() -> None:
    _Ticker.currencies = {}
    provider = YahooProvider(sleep=_no_pause)
    with activate(_market()), mock.patch.object(yfinance, "Ticker", _Ticker):
        london = provider.fetch("VUSA.L")
        us = provider.fetch("SPY")
    assert london is not None and london.currency is None
    assert us is not None and us.currency == "USD"


def test_a_failing_metadata_lookup_is_not_an_error() -> None:
    class _Broken(_Ticker):
        def get_history_metadata(self) -> dict[str, Any]:
            raise RuntimeError("Too Many Requests")

    provider = YahooProvider(sleep=_no_pause)
    with activate(_market()), mock.patch.object(yfinance, "Ticker", _Broken):
        found = provider.fetch("SPY")
    assert found is not None and found.currency == "USD"


# ------------------------------------------------------------- the cache
def _clock() -> datetime:
    return datetime(2024, 1, 10, 12, 0, 0)


def test_the_declared_currency_survives_the_disk_cache(tmp_path: Path) -> None:
    cache = SeriesCache(tmp_path, now=_clock)
    cache.put(("VUKE.L", "max", "1d"), _yahoo("VUKE.L", "GBp"))
    again = SeriesCache(tmp_path, now=_clock)
    found = again.get(("VUKE.L", "max", "1d"))
    assert found is not None and found.currency == "GBp"


def _old_entry(tmp_path: Path, symbol: str, source: str, currency: str) -> None:
    """A cache entry written before the currency was read from Yahoo."""
    cache = SeriesCache(tmp_path, now=_clock)
    key = (symbol, "max", "1d")
    csv_path, meta_path = cache._paths(key)
    tmp_path.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"date": INDEX.strftime("%Y-%m-%d"), "value": PRICES.to_numpy()}).to_csv(
        csv_path, index=False
    )
    meta = {
        "symbol": symbol,
        "period": "max",
        "interval": "1d",
        "source": source,
        "resolved_symbol": None,
        "currency": currency,
        "stored_at": _clock().strftime("%Y-%m-%dT%H:%M:%S"),
    }
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


def test_an_old_yahoo_entry_is_fetched_again(tmp_path: Path) -> None:
    # its currency is the old suffix guess (VUSA.L: USD): not to be trusted
    _old_entry(tmp_path, "VUSA.L", "yahoo", "USD")
    assert not SeriesCache(tmp_path, now=_clock).contains(("VUSA.L", "max", "1d"))


def test_an_old_justetf_entry_still_works(tmp_path: Path) -> None:
    _old_entry(tmp_path, "IE00B4L5Y983", "justetf", "EUR")
    found = SeriesCache(tmp_path, now=_clock).get(("IE00B4L5Y983", "max", "1d"))
    assert found is not None and found.currency == "EUR"
    pd.testing.assert_series_equal(found.series, PRICES, check_freq=False, check_names=False)


# ------------------------------------------------- exposure and the report
def test_a_london_fund_without_holdings_is_not_assumed_in_dollars() -> None:
    from portfolio_xray.config.models import AppConfig, InstrumentConfig
    from portfolio_xray.pipeline import _currency_map

    isin = "IE00B3XXRP09"
    config = AppConfig(instruments={isin: InstrumentConfig(ticker="VUSA.L")})
    diag = Diagnostics()
    out = _currency_map(config, ["VUSA.L"], {"VUSA.L": isin}, [], diag, {})
    assert out["VUSA.L"] == {"OTHER": 1.0}
    assert diag.has("currency_unknown_quote") and not diag.has("currency_assumed_quote")


@pytest.mark.parametrize("language", ["it", "en"])
def test_the_currency_section_says_which_prices_are_not_converted(language: str) -> None:
    from types import SimpleNamespace

    from portfolio_xray.config.models import AppConfig
    from portfolio_xray.report.i18n import Translator
    from portfolio_xray.report.model import Callout
    from portfolio_xray.report.sections import currency

    _, diag = _convert(_yahoo("VUKE.L", "GBp"))
    _, unknown = _convert(_yahoo("XXXX.ZZ", None))
    diag.extend(unknown)
    analysis = SimpleNamespace(
        currency_exposure={"EUR": 1000.0},
        total_value=1000.0,
        currency_metrics={"usd_pct": 0.0, "eur_pct": 1.0},
        diagnostics=diag,
        as_of=date(2026, 12, 25),
    )
    t = Translator(language)
    section = currency(analysis, AppConfig(), t)  # type: ignore[arg-type]
    callouts = [b.text for b in section.blocks if isinstance(b, Callout)]
    pence = next(c for c in callouts if "VUKE.L" in c)
    unknown_text = next(c for c in callouts if "XXXX.ZZ" in c)
    assert "GBp" in pence
    if language == "it":
        assert "non vengono convertiti" in pence and "non è nota" in unknown_text
    else:
        assert "not converted" in pence and "not known" in unknown_text


@pytest.mark.parametrize("override", ["GBP", "GBp", "GBX"])
def test_an_exposure_is_in_pounds_never_in_pence(override: str) -> None:
    from portfolio_xray.config.models import AppConfig, InstrumentConfig
    from portfolio_xray.pipeline import _currency_map

    isin = "IE00B3XXRP09"
    config = AppConfig(instruments={isin: InstrumentConfig(ticker="VUSA.L")})
    sources = config.sources.model_copy(update={"ticker_currency_overrides": {"VUSA.L": override}})
    config = config.model_copy(update={"sources": sources})
    out = _currency_map(config, ["VUSA.L"], {"VUSA.L": isin}, [], Diagnostics(), {})
    assert out["VUSA.L"] == {"GBP": 1.0}
