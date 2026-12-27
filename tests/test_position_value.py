"""A position typed without a value is worth its quantity at the last price in
euro: a price in another currency is converted (pence divided by 100 first),
one already in euro is not converted again, and one that cannot be converted
leaves the position at its average cost, with a warning."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from portfolio_xray.config.models import AppConfig, InstrumentConfig
from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.pipeline import _build_sources, _last_close, _value_from_market
from portfolio_xray.portfolio.schema import Portfolio, Position
from portfolio_xray.report.i18n import Translator
from portfolio_xray.testing.fakes import FakeHttp, FakeYahoo, activate, justetf_routes
from portfolio_xray.testing.synthetic import SeriesSpec, SyntheticMarket

END = date(2025, 6, 30)
DAYS = pd.bdate_range(end=END, periods=60)
ISIN = "IE00B3XXRP09"
QUANTITY = 10.0
COST = 40.0


def _flat(value: float) -> pd.Series:
    return pd.Series(value, index=DAYS)


def _config(ticker: str, tmp_path: Path, sources: list[str] | None = None) -> AppConfig:
    config = AppConfig(instruments={ISIN: InstrumentConfig(ticker=ticker)})
    lookthrough = config.model.lookthrough.model_copy(update={"holdings_dir": str(tmp_path)})
    model = config.model.model_copy(update={"lookthrough": lookthrough})
    source_cfg = config.sources.model_copy(
        update={"fx_from_ecb": False, "etf_price_sources": sources or ["yahoo"]}
    )
    return config.model_copy(update={"model": model, "sources": source_cfg})


def _portfolio() -> Portfolio:
    position = Position(
        isin=ISIN, name="SOME FUND", quantity=QUANTITY, value=0.0, average_cost=COST
    )
    return Portfolio(positions=(position,), total_value=0.0, cash=0.0)


def _value(
    config: AppConfig,
    extra: dict[str, pd.Series],
    currencies: dict[str, str],
    http: FakeHttp | None = None,
) -> tuple[Position, Diagnostics]:
    yahoo = FakeYahoo(SyntheticMarket(end=END), extra=extra, currencies=currencies)
    diagnostics = Diagnostics()
    with activate(yahoo, http or FakeHttp()):
        valued = _value_from_market(_portfolio(), config, diagnostics)
    found = valued.get(ISIN)
    assert found is not None
    return found, diagnostics


@pytest.fixture(autouse=True)
def _here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # the ticker and price caches are relative paths


def test_a_price_in_pence_is_divided_by_100_and_converted(tmp_path: Path) -> None:
    # 3000 pence = 30 GBP; at 0.85 GBP per EUR, 35.29 EUR (not 3000 EUR)
    found, diag = _value(
        _config("VUKE.L", tmp_path),
        {"VUKE.L": _flat(3000.0), "EURGBP=X": _flat(0.85)},
        {"VUKE.L": "GBp", "EURGBP=X": "GBP"},
    )
    assert found.price == pytest.approx(30.0 / 0.85, rel=1e-6)
    assert found.value == pytest.approx(QUANTITY * 30.0 / 0.85, abs=0.01)
    assert not diag.has("fund_valued_at_cost")


def test_a_price_in_pounds_is_converted(tmp_path: Path) -> None:
    found, _ = _value(
        _config("VUSA.L", tmp_path),
        {"VUSA.L": _flat(80.0), "EURGBP=X": _flat(0.80)},
        {"VUSA.L": "GBP"},
    )
    assert found.value == pytest.approx(QUANTITY * 100.0, abs=0.01)


def test_a_price_in_dollars_is_converted_once(tmp_path: Path) -> None:
    found, _ = _value(
        _config("CSPX.L", tmp_path),
        {"CSPX.L": _flat(500.0), "EURUSD=X": _flat(1.25)},
        {"CSPX.L": "USD"},
    )
    assert found.value == pytest.approx(QUANTITY * 400.0, abs=0.01)


def test_a_price_in_euro_is_not_converted(tmp_path: Path) -> None:
    found, _ = _value(
        _config("VUSA.DE", tmp_path),
        {"VUSA.DE": _flat(90.0), "EURUSD=X": _flat(1.25), "EURGBP=X": _flat(0.80)},
        {"VUSA.DE": "EUR"},
    )
    assert found.value == pytest.approx(QUANTITY * 90.0, abs=0.01)


def test_a_justetf_price_is_not_converted(tmp_path: Path) -> None:
    market = SyntheticMarket(end=END)
    market.register(SeriesSpec(ISIN, start=date(2024, 1, 1)))
    http = FakeHttp()
    justetf_routes(http, market)
    found, _ = _value(
        _config("CSPX.L", tmp_path, sources=["justetf", "yahoo"]),
        {"CSPX.L": _flat(500.0), "EURUSD=X": _flat(1.25)},
        {"CSPX.L": "USD"},
        http,
    )
    in_euro = float(market.series(ISIN).iloc[-1])
    assert found.value == pytest.approx(QUANTITY * in_euro, abs=0.01)


def test_without_the_exchange_rate_the_position_is_valued_at_cost(tmp_path: Path) -> None:
    found, diag = _value(
        _config("VUKE.L", tmp_path),
        {"VUKE.L": _flat(3000.0)},  # no EURGBP=X
        {"VUKE.L": "GBp"},
    )
    assert found.value == pytest.approx(QUANTITY * COST, abs=0.01)
    note = next(d for d in diag if d.code == "fund_valued_at_cost_fx")
    assert note.severity == "warning"
    assert "GBp" in note.message and note.context["currency"] == "GBp"
    for language in ("it", "en"):
        text = Translator(language).diagnostic(note)
        assert "GBp" in text
        assert text != note.message or language == "en"  # a template, not the fallback


def test_a_price_of_unknown_currency_is_valued_at_cost(tmp_path: Path) -> None:
    found, diag = _value(_config("XXXX.ZZ", tmp_path), {"XXXX.ZZ": _flat(3000.0)}, {})
    assert found.value == pytest.approx(QUANTITY * COST, abs=0.01)
    note = next(d for d in diag if d.code == "fund_valued_at_cost_fx")
    assert note.context["currency"] == "unknown"


# ------------------------------------------ one currency for the whole pipeline
def _collapsed() -> pd.Series:
    prices = _flat(100.0)
    prices.iloc[-4:] = 1.0
    return prices


@pytest.mark.parametrize(
    ("declared", "override", "expected"),
    [
        ("GBp", "GBP", 1.25),
        ("GBX", "GBP", 1.25),
        ("GBP", "GBp", 0.0125),
        ("GBP", "GBX", 0.0125),
        ("GBP", None, 1.25),
        ("GBp", None, 0.0125),
    ],
)
@pytest.mark.parametrize("served_as", ["VUKE.L", "ALT.L"])
def test_the_currency_override_decides_the_unit_of_a_stock_everywhere(
    declared: str, override: str | None, expected: float, served_as: str, tmp_path: Path
) -> None:
    # the last price is 1, whatever came before; the override names the listing served
    config = _config("VUKE.L", tmp_path)
    stock = config.instruments[ISIN].model_copy(
        update={"security_type": "common_stock", "ticker_alternatives": ["ALT.L"]}
    )
    overrides = {} if override is None else {served_as: override}
    sources = config.sources.model_copy(update={"ticker_currency_overrides": overrides})
    config = config.model_copy(update={"instruments": {ISIN: stock}, "sources": sources})
    series = {served_as: _collapsed(), "EURGBP=X": _flat(0.80)}
    found, _ = _value(config, series, {served_as: declared})
    assert found.price == pytest.approx(expected)
    assert found.value == pytest.approx(QUANTITY * expected, abs=0.01)

    yahoo = FakeYahoo(SyntheticMarket(end=END), extra=series, currencies={served_as: declared})
    diagnostics = Diagnostics()
    with activate(yahoo, FakeHttp()):
        fetcher = _build_sources(config, ["VUKE.L"], {"VUKE.L": ISIN}, END, diagnostics)
        assert _last_close(fetcher, "VUKE.L") == pytest.approx(expected)
    assert diagnostics.has("scale_jump_kept")
