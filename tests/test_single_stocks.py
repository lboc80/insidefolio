"""Single stocks from the portfolio file alone: the whole analysis, on the
reference scenario's fakes plus the stocks of :mod:`insidefolio.testing.stocks`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from insidefolio.config import AppConfig, ConfigError, load_config
from insidefolio.config.models import InstrumentConfig
from insidefolio.diagnostics import Diagnostics
from insidefolio.importers.standard import load_portfolio
from insidefolio.lookthrough.overlap import overlap_summary
from insidefolio.pipeline import (
    PortfolioAnalysis,
    _value_from_market,
    _warn_not_converted,
    run_analysis,
)
from insidefolio.portfolio.schema import InstrumentType, Portfolio
from insidefolio.prices.fx import SUBUNITS
from insidefolio.prices.panel import SeriesFetcher
from insidefolio.prices.yahoo import YahooProvider
from insidefolio.report.build import build_document
from insidefolio.report.i18n import Translator
from insidefolio.report.renderers.markdown import MarkdownOptions, MarkdownRenderer
from insidefolio.testing.fakes import activate
from insidefolio.testing.openfigi_fake import FakeOpenFigi, install
from insidefolio.testing.scenario import ReferenceScenario, reference_scenario
from insidefolio.testing.stocks import (
    STOCKS,
    Stock,
    add_stocks,
    etfcompare_holdings,
    stock_listings,
)
from insidefolio.web.manual import Row, check, to_csv

_EXCHANGE_OF_SUFFIX = {".DE": "GY", ".MI": "IM"}
WORLD = "IE00B4L5Y983"
EM = "IE00BKM4GZ66"
BTP = "IT0005547408"
_BTP_LISTING = [{"ticker": "BTPS 3.25 06/13/27 VALR", "exchCode": "MOT", "marketSector": "Govt"}]


def _fund_listings(example_config: AppConfig) -> dict[str, list[dict[str, str]]]:
    entries: dict[str, list[dict[str, str]]] = {}
    for isin, inst in example_config.instruments.items():
        symbol, _, suffix = str(inst.ticker).partition(".")
        entries[isin] = [
            {
                "ticker": symbol,
                "exchCode": _EXCHANGE_OF_SUFFIX["." + suffix],
                "securityType": "ETP",
                "securityType2": "Mutual Fund",
            }
        ]
    # the scenario's Xetra listing of the core fund is delisted; Milan has data
    entries[WORLD][0].update(ticker="SWDA", exchCode="IM")
    return entries


def write_portfolio(path: Path, positions: list[dict[str, Any]]) -> Path:
    body = {
        "label": "Test",
        "extracted_at": "2025-06-30T12:00:00Z",
        "cash": 0,
        "positions": positions,
    }
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def line(
    isin: str, name: str, value: float, quantity: float = 10.0, **extra: Any
) -> dict[str, Any]:
    row = {"instrument": name, "isin": isin, "quantity": quantity, "market_value": value}
    return {**row, "avg_cost": value / quantity, **extra}


@pytest.fixture
def scenario() -> ReferenceScenario:
    scenario = reference_scenario()
    add_stocks(scenario.yahoo)
    etfcompare_holdings(scenario.http, WORLD, "world")
    etfcompare_holdings(scenario.http, EM, "em")
    return scenario


@pytest.fixture
def openfigi(
    example_config: AppConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> FakeOpenFigi:
    monkeypatch.chdir(tmp_path)
    fake = FakeOpenFigi({**_fund_listings(example_config), **stock_listings(), BTP: _BTP_LISTING})
    install(monkeypatch, fake)
    return fake


def analyse(
    scenario: ReferenceScenario, path: Path, config: AppConfig | None = None
) -> PortfolioAnalysis:
    with activate(scenario.yahoo, scenario.http):
        return run_analysis(config or AppConfig(), path, as_of=scenario.as_of)


def eur_last(scenario: ReferenceScenario, stock: Stock) -> float:
    """The stock's last close in euro, from the fakes."""
    close = float(scenario.yahoo.daily(stock.ticker).iloc[-1])
    base, divisor = SUBUNITS.get(stock.currency, (stock.currency, 1.0))
    if base == "EUR":
        return close / divisor
    rate = scenario.fx if base == "USD" else scenario.yahoo.daily(f"EUR{base}=X")
    return close / divisor / float(rate.iloc[-1])


def stock_line(scenario: ReferenceScenario, stock: Stock, value: float) -> dict[str, Any]:
    """A line worth ``value`` euro at the market price, in the stock's currency."""
    quantity = round(value / eur_last(scenario, stock), 4)
    currency, divisor = SUBUNITS.get(stock.currency, (stock.currency, 1.0))
    own = {"price": stock.last, "avg_cost": stock.last / divisor, "currency": currency}
    return line(stock.isin, stock.name, value, quantity, **own)


def mixed_portfolio(tmp_path: Path, scenario: ReferenceScenario) -> Path:
    stocks = [stock_line(scenario, s, 2000.0) for s in STOCKS.values()]
    funds = [
        line(WORLD, "ISHARES CORE MSCI WORLD UCITS ETF", 30000.0),
        line(EM, "ISHARES CORE MSCI EM IMI UCITS ETF", 8000.0),
    ]
    return write_portfolio(tmp_path / "mixed.json", funds + stocks)


def test_stocks_are_typed_and_never_asked_to_fund_sources(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    result = analyse(scenario, mixed_portfolio(tmp_path, scenario))
    kinds = {p.isin: p.instrument_type for p in result.portfolio.positions}
    assert all(kinds[s.isin] is InstrumentType.STOCK for s in STOCKS.values())
    assert kinds[WORLD] is InstrumentType.FUND and kinds[EM] is InstrumentType.FUND
    assert {s.ticker for s in STOCKS.values()} <= set(result.tickers)
    asked = " ".join(url + json.dumps(params) for url, params in scenario.http.calls)
    for stock in STOCKS.values():
        assert stock.isin not in asked  # neither justETF nor etfcompare
    assert WORLD in asked


def test_stocks_are_priced_on_their_home_exchange_and_converted_to_euro(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    result = analyse(scenario, mixed_portfolio(tmp_path, scenario))
    ticker = {p.isin: t for p, t in zip(result.portfolio.funds, result.tickers, strict=True)}
    assert {s.isin: ticker[s.isin] for s in STOCKS.values()} == {
        s.isin: s.ticker for s in STOCKS.values()
    }
    distrusted = {
        d.context["isin"] for d in result.diagnostics if d.code == "market_price_distrusted"
    }
    assert not distrusted & {s.isin for s in STOCKS.values()}
    for stock in STOCKS.values():
        assert result.values[stock.ticker] == pytest.approx(2000.0, rel=1e-3)
    assert not result.diagnostics.has("fx_rate_missing")
    assert not result.diagnostics.has("fx_unsupported_currency")


# ------------------------------------------------------------- look-through
def _stocks_only(tmp_path: Path, scenario: ReferenceScenario) -> Path:
    lines = [stock_line(scenario, s, 1000.0 * (i + 1)) for i, s in enumerate(STOCKS.values())]
    return write_portfolio(tmp_path / "stocks.json", lines)


def test_a_mixed_portfolio_without_yaml_is_looked_through(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    result = analyse(scenario, mixed_portfolio(tmp_path, scenario))
    lt = result.lookthrough
    assert lt is not None
    coverage = lt.coverage.set_index("fund")
    for stock in STOCKS.values():
        assert coverage.loc[stock.ticker, "covered"] == 1.0
        assert coverage.loc[stock.ticker, "note"] == "single stock"
        own = lt.rows[lt.rows["fund"] == stock.ticker]
        assert len(own) == 1 and own["weight"].iloc[0] == 100.0
        assert own["isin"].iloc[0] == stock.isin and not own["residual"].iloc[0]
    eni = lt.rows[lt.rows["fund"] == "ENI.MI"].iloc[0]
    assert (eni["name"], eni["country"], eni["sector"]) == ("Eni S.p.A.", "Italy", "Energy")
    nestle = lt.rows[lt.rows["fund"] == "NESN.SW"].iloc[0]
    assert nestle["sector"] == "Consumer Staples"  # Yahoo's "Consumer Defensive"
    # stocks are not funds: no pair, matrix or Venn with them
    paired = set(lt.pairs["fund_a"]) | set(lt.pairs["fund_b"])
    assert not paired & {s.ticker for s in STOCKS.values()}
    assert (tmp_path / "holdings" / "stocks.json").is_file()


def test_apple_held_directly_and_in_a_fund_is_one_company(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    result = analyse(scenario, mixed_portfolio(tmp_path, scenario))
    lt = result.lookthrough
    assert lt is not None
    apple = lt.companies[lt.companies["company"].str.upper().str.startswith("APPLE INC")]
    assert len(apple) == 1
    row = apple.iloc[0]
    held_by = set(str(row["funds"]).split(", "))
    assert "AAPL" in held_by and "SWDA" in held_by
    direct_value = result.values["AAPL"]
    assert row["value"] > direct_value
    direct = lt.direct.set_index("company")
    assert direct.loc[row["company"], "direct"] == pytest.approx(direct_value)
    assert direct.loc[row["company"], "in_funds"] == pytest.approx(row["value"] - direct_value)
    # a direct stock is not a fund: Apple is not "in more than one fund" for it
    assert lt.overlap is not None
    funds_only = overlap_summary(lt.rows[~lt.rows["fund"].isin(result.stocks)])
    assert funds_only is not None and lt.overlap.n_multi == funds_only.n_multi
    itemised = lt.rows[~lt.rows["residual"]]
    assert lt.overlap.base == pytest.approx(float(itemised["value_eur"].sum()))  # stocks included


def test_a_portfolio_of_stocks_only(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    result = analyse(scenario, _stocks_only(tmp_path, scenario))
    assert {s.ticker for s in STOCKS.values()} == set(result.tickers)
    lt = result.lookthrough
    assert lt is not None
    assert lt.coverage_summary.fraction == pytest.approx(1.0)
    assert not lt.coverage_summary.approximate
    assert lt.pairs.empty and lt.direct.empty
    assert len(lt.companies) == len(STOCKS)
    # the currency of each company is that of its country, not of its listing
    values = {s.ticker: result.values[s.ticker] for s in STOCKS.values()}
    total = sum(values.values())
    usd = (values["AAPL"] + values["BRK-B"]) / total
    eur = (values["ENI.MI"] + values["SAN.MC"]) / total
    exposure = result.currency_exposure
    share = {k: v / sum(exposure.values()) for k, v in exposure.items()}
    assert share["USD"] == pytest.approx(usd)
    assert share["EUR"] == pytest.approx(eur)
    assert share["CHF"] == pytest.approx(values["NESN.SW"] / total)
    assert share["GBP"] == pytest.approx(values["BP.L"] / total)
    assert not result.diagnostics.has("currency_assumed_quote")
    assert not result.diagnostics.has("holdings_unavailable")


def test_apple_quoted_in_milan_and_new_york_uses_aapl_and_counts_as_dollars(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    path = write_portfolio(tmp_path / "apple.json", [stock_line(scenario, STOCKS["apple"], 5000.0)])
    result = analyse(scenario, path)
    assert result.tickers == ["AAPL"]
    assert set(result.currency_exposure) == {"USD"}


def test_without_country_or_sector_the_isin_stands_in_with_a_warning(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    scenario.yahoo.infos["NESN.SW"] = {"longName": "Nestlé S.A."}  # no country nor sector
    scenario.yahoo.info_errors.add("BP.L")  # a network error
    result = analyse(scenario, _stocks_only(tmp_path, scenario))
    lt = result.lookthrough
    assert lt is not None
    nestle = lt.rows[lt.rows["fund"] == "NESN.SW"].iloc[0]
    assert (nestle["country"], nestle["sector"]) == ("Switzerland", "n/a")
    bp = lt.rows[lt.rows["fund"] == "BP.L"].iloc[0]
    assert (bp["name"], bp["country"]) == ("BP PLC", "United Kingdom")
    estimated = {
        d.context["ticker"]
        for d in result.diagnostics
        if d.code == "lookthrough_stock_country_estimated"
    }
    assert estimated == {"NESN.SW", "BP.L"}
    assert lt.coverage_summary.fraction == pytest.approx(1.0)
    cached = json.loads((tmp_path / "holdings" / "stocks.json").read_text(encoding="utf-8"))
    assert STOCKS["bp"].isin not in cached  # the error is not remembered
    assert cached[STOCKS["nestle"].isin]["profile"]["country"] is None

    it = _markdown(result, tmp_path, "it")
    assert "Yahoo non indica il paese, quindi è stimato dall'ISIN (Svizzera)" in it
    assert "Yahoo non indica il settore" in it
    assert "Yahoo gives no" not in it


# ------------------------------------------------------------- with a bond
def test_funds_shares_and_a_bond_without_yaml(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    btp = line(BTP, "BTP VALORE SC GIU27 EUR CUM", 8108.0, 8000.0, price=101.35, avg_cost=100.0)
    funds = [
        line(WORLD, "ISHARES CORE MSCI WORLD UCITS ETF", 30000.0),
        line(EM, "ISHARES CORE MSCI EM IMI UCITS ETF", 8000.0),
    ]
    stocks = [stock_line(scenario, s, 2000.0) for s in STOCKS.values()]
    result = analyse(scenario, write_portfolio(tmp_path / "all.json", [*funds, *stocks, btp]))
    assert set(result.bond_values) == {BTP}
    assert result.stocks == {s.ticker for s in STOCKS.values()}
    assert len(result.funds) == 2 and not set(result.funds) & result.stocks
    assert result.lookthrough is not None
    assert not result.diagnostics.has("bond_not_configured")


# ---------------------------------------------------------------- the report
def _markdown(result: PortfolioAnalysis, tmp_path: Path, language: str) -> str:
    config = AppConfig.model_validate({"report": {"language": language}})
    path = tmp_path / f"report_{language}.md"
    MarkdownRenderer(path, Translator(language), MarkdownOptions(png=False)).render(
        build_document(result, config)
    )
    return path.read_text(encoding="utf-8")


def test_the_report_counts_stocks_apart_and_never_calls_them_funds(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    result = analyse(scenario, mixed_portfolio(tmp_path, scenario))
    en = _markdown(result, tmp_path, "en")
    assert "2 funds, 6 single stocks, 0 individual bonds" in en
    assert "Companies held directly and through funds" in en
    assert "ETF sleeve" not in en and "fund sleeve" not in en
    it = _markdown(result, tmp_path, "it")
    assert "2 fondi, 6 azioni singole, 0 obbligazioni singole" in it
    assert "Aziende detenute sia direttamente sia tramite fondi" in it
    assert "quota ETF" not in it.lower()
    # the coverage table names the stocks' source and kind in each language
    assert "| azione singola |" in it and "single stock" not in it
    assert "Yahoo (profilo della società)" in it
    assert "| single stock |" in en and "Yahoo (company profile)" in en


def test_an_etf_only_report_keeps_its_count() -> None:
    from insidefolio.report.build import _positions

    class Only:
        funds = ["A", "B"]
        stocks: frozenset[str] = frozenset()
        bond_values = {"X": 1.0}

    assert _positions(Only(), Translator("en")) == "2 funds, 1 individual bonds"  # type: ignore[arg-type]


# ----------------------------------------------------------------- the web page
def test_a_stock_typed_into_the_web_page_is_analysed(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    apple = STOCKS["apple"]
    rows, errors = check(
        [
            Row(WORLD, "World", "300", "80"),
            Row(apple.isin, "", str(round(3000.0 / eur_last(scenario, apple), 4)), "150"),
        ]
    )
    assert errors == []
    path = tmp_path / "typed.csv"
    path.write_text(to_csv(rows), encoding="utf-8")
    result = analyse(scenario, path)
    assert "AAPL" in result.stocks
    assert result.values["AAPL"] == pytest.approx(3000.0, rel=1e-3)
    assert result.lookthrough is not None


def test_an_unknown_openfigi_type_is_said_up_front(
    scenario: ReferenceScenario,
    example_config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    listings = {**_fund_listings(example_config), **stock_listings()}
    listings[EM] = [{**listings[EM][0], "securityType2": "Unit"}]
    install(monkeypatch, FakeOpenFigi(listings))
    positions = [
        line(WORLD, "ISHARES CORE MSCI WORLD UCITS ETF", 30000.0),
        line(EM, "ISHARES CORE MSCI EM IMI UCITS ETF", 8000.0),
    ]
    result = analyse(scenario, write_portfolio(tmp_path / "odd.json", positions))
    [warning] = [d for d in result.diagnostics if d.code == "security_type_unknown"]
    assert warning.context["isin"] == EM
    it = _markdown(result, tmp_path, "it")
    first = it.split("\n## ")[1]
    assert "OpenFIGI lo classifica come Unit" in first and "`security_type:`" in first


# --------------------------------------------- missing rates, price sources
def _bl_weights(result: PortfolioAnalysis) -> dict[str, float]:
    return {str(t): float(w) for t, w in result.black_litterman.prior_weights.items()}


def test_without_the_exchange_rate_the_value_of_the_file_stands(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    path = mixed_portfolio(tmp_path, scenario)
    expected = _bl_weights(analyse(scenario, path))
    # the franc is near the euro: the unconverted price is within the tolerance
    scenario.yahoo.unavailable.add("EURCHF=X")
    result = analyse(scenario, path)
    assert _bl_weights(result)["NESN.SW"] == pytest.approx(expected["NESN.SW"], rel=1e-3)
    [note] = [d for d in result.diagnostics if d.code == "market_price_not_converted"]
    assert note.context["ticker"] == "NESN.SW" and note.context["currency"] == "CHF"
    for language in ("it", "en"):
        text = _markdown(result, tmp_path, language)
        assert Translator(language).diagnostic(note) in text
    assert Translator("it").diagnostic(note) != note.message


def test_a_missing_dollar_rate_is_said_in_the_report(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    path = write_portfolio(
        tmp_path / "usd.json",
        [
            line(WORLD, "ISHARES CORE MSCI WORLD UCITS ETF", 30000.0),
            stock_line(scenario, STOCKS["apple"], 2000.0),
        ],
    )
    scenario.yahoo.unavailable.add("EURUSD=X")
    config = AppConfig.model_validate({"sources": {"fx_from_ecb": False}})
    result = analyse(scenario, path, config)
    [missing] = [d for d in result.diagnostics if d.code == "fx_missing"]
    [note] = [d for d in result.diagnostics if d.code == "market_price_not_converted"]
    assert note.context["currency"] == "USD"
    for language in ("it", "en"):
        text = _markdown(result, tmp_path, language)
        for d in (missing, note):
            assert Translator(language).diagnostic(d) in text


def _justetf_only() -> AppConfig:
    return AppConfig.model_validate({"sources": {"etf_price_sources": ["justetf"]}})


def test_stocks_are_priced_on_yahoo_whatever_the_sources_of_the_etfs(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    positions = [
        line(EM, "ISHARES CORE MSCI EM IMI UCITS ETF", 8000.0),
        stock_line(scenario, STOCKS["eni"], 2000.0),
        stock_line(scenario, STOCKS["bp"], 2000.0),
    ]
    path = write_portfolio(tmp_path / "mixed.json", positions)
    result = analyse(scenario, path, _justetf_only())
    assert result.stocks == {"ENI.MI", "BP.L"} and len(result.funds) == 1
    assert not result.diagnostics.has("fund_without_prices")
    assert not result.diagnostics.has("fx_rate_missing")
    # the ETF keeps the source the user chose
    [fund] = result.funds
    assert fund not in {ticker for ticker, _, _ in scenario.yahoo.calls}


def test_a_typed_stock_in_pence_is_converted_with_justetf_only(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    bp = STOCKS["bp"]
    quantity = round(3000.0 / eur_last(scenario, bp), 4)
    path = tmp_path / "typed.csv"
    path.write_text(
        to_csv([Row(EM, "EM", "300", "30"), Row(bp.isin, "BP", str(quantity), "1")]),
        encoding="utf-8",
    )
    result = analyse(scenario, path, _justetf_only())
    assert result.values["BP.L"] == pytest.approx(3000.0, rel=1e-3)
    assert not result.diagnostics.has("fund_valued_at_cost_fx")


def test_the_type_alone_in_a_yaml_file_is_enough(
    scenario: ReferenceScenario,
    example_config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # what the warning about an unknown type tells the user to write
    monkeypatch.chdir(tmp_path)
    stock = STOCKS["berkshire"]
    odd = [{**e, "securityType2": "Unit"} for e in stock.figi if e["exchCode"] == "US"]
    install(monkeypatch, FakeOpenFigi({**_fund_listings(example_config), stock.isin: odd}))
    settings = tmp_path / "config.yaml"
    settings.write_text(f"instruments:\n  {stock.isin}:\n    security_type: common_stock\n")
    positions = [
        line(WORLD, "ISHARES CORE MSCI WORLD UCITS ETF", 30000.0),
        stock_line(scenario, stock, 2000.0),
    ]
    path = write_portfolio(tmp_path / "odd.json", positions)
    result = analyse(scenario, path, load_config(settings).config)
    assert result.stocks == {"BRK-B"}
    low, high = result.bounds["BRK-B"]
    assert low < 2000 / 32000 < high
    assert not result.diagnostics.has("security_type_unknown")


# ------------------------------------- the value said is the value the models use
@pytest.mark.parametrize(("quantity", "price"), [(10.0, 110.0), (300.0, 3.33)])
def test_the_value_kept_without_a_rate_is_the_one_black_litterman_weighs(
    quantity: float,
    price: float,
    scenario: ReferenceScenario,
    openfigi: FakeOpenFigi,
    tmp_path: Path,
) -> None:
    apple, eni = STOCKS["apple"], STOCKS["eni"]
    positions = [
        line(apple.isin, apple.name, 1000.0, quantity, price=price, currency="EUR"),
        stock_line(scenario, eni, 1000.0),
    ]
    scenario.yahoo.unavailable.add("EURUSD=X")
    config = AppConfig.model_validate({"sources": {"fx_from_ecb": False}})
    path = write_portfolio(tmp_path / "pair.json", positions)
    result = analyse(scenario, path, config)
    [note] = [d for d in result.diagnostics if d.code == "market_price_not_converted"]
    assert note.context["value"] == "1,000.00"
    assert _bl_weights(result) == pytest.approx({"AAPL": 0.5, "ENI.MI": 0.5}, abs=1e-4)


def _typed(path: Path, *rows: Row) -> Path:
    path.write_text(to_csv(list(rows)), encoding="utf-8")
    return path


def test_a_typed_position_valued_at_cost_says_so_in_the_report(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    apple, eni = STOCKS["apple"], STOCKS["eni"]
    quantity = round(1000.0 / eur_last(scenario, eni), 4)
    path = _typed(
        tmp_path / "typed.csv",
        Row(apple.isin, "Apple", "10", "100"),
        Row(eni.isin, "Eni", str(quantity), "10"),
    )
    scenario.yahoo.unavailable.add("EURUSD=X")
    config = AppConfig.model_validate({"sources": {"fx_from_ecb": False}})
    result = analyse(scenario, path, config)
    [note] = [d for d in result.diagnostics if d.code == "fund_valued_at_cost_fx"]
    assert note.context["value"] == "1,000.00"
    assert _bl_weights(result) == pytest.approx({"AAPL": 0.5, "ENI.MI": 0.5}, abs=1e-3)
    for language in ("it", "en"):
        first = _markdown(result, tmp_path, language).split("\n## ")[1]
        assert Translator(language).diagnostic(note) in first


def test_a_typed_position_without_a_price_says_its_cost_in_the_report(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    # no price of its own, but a proxy to be analysed with
    apple, eni = STOCKS["apple"], STOCKS["eni"]
    path = _typed(
        tmp_path / "typed.csv",
        Row(apple.isin, "Apple", "10", "100"),
        Row(eni.isin, "Eni", "9", "1"),
    )
    config = AppConfig.model_validate(
        {"instruments": {apple.isin: {"ticker": "GONE", "bounds": [0, 1], "proxy": "ENI.MI"}}}
    )
    result = analyse(scenario, path, config)
    [note] = [d for d in result.diagnostics if d.code == "fund_valued_at_cost"]
    assert result.values["GONE"] == 1000.0
    for language in ("it", "en"):
        first = _markdown(result, tmp_path, language).split("\n## ")[1]
        assert Translator(language).diagnostic(note) in first


@pytest.mark.parametrize(("declared", "override"), [("GBp", "GBP"), ("GBP", "GBp")])
def test_a_typed_stock_is_valued_in_the_overridden_currency(
    declared: str,
    override: str,
    scenario: ReferenceScenario,
    openfigi: FakeOpenFigi,
    tmp_path: Path,
) -> None:
    bp = STOCKS["bp"]
    prices = scenario.yahoo.daily("BP.L")
    prices = prices / float(prices.iloc[-1])  # last price: 1
    prices.iloc[:-4] *= 100.0
    scenario.yahoo.extra["BP.L"] = prices
    scenario.yahoo.currencies["BP.L"] = declared
    rate = float(scenario.yahoo.daily("EURGBP=X").iloc[-1])
    expected = 1000.0 / rate / (100.0 if override == "GBp" else 1.0)
    path = _typed(
        tmp_path / "typed.csv", Row(EM, "EM", "300", "30"), Row(bp.isin, "BP", "1000", "100")
    )
    config = AppConfig.model_validate(
        {"sources": {"ticker_currency_overrides": {"BP.L": override}}}
    )
    result = analyse(scenario, path, config)
    assert result.values["BP.L"] == pytest.approx(expected, abs=0.01)
    [fund] = result.funds
    total = expected + result.values[fund]
    assert _bl_weights(result)["BP.L"] == pytest.approx(expected / total, rel=0.01)
    assert result.diagnostics.has("scale_jump_kept")


# ----------------------------------------------------- bounds that leave no room
def _bounded(tmp_path: Path, instruments: dict[str, Any], **model: Any) -> AppConfig:
    settings = tmp_path / "config.yaml"
    data = {
        "model": {"bounds_mode": "fixed", "bounds_delta": 0.05, **model},
        "instruments": instruments,
    }
    settings.write_text(json.dumps(data))  # JSON is YAML
    return load_config(settings).config


def _apple_and_eni(tmp_path: Path, scenario: ReferenceScenario) -> Path:
    return write_portfolio(
        tmp_path / "pair.json",
        [
            stock_line(scenario, STOCKS["apple"], 1000.0),
            stock_line(scenario, STOCKS["eni"], 9000.0),
        ],
    )


APPLE, ENI = STOCKS["apple"].isin, STOCKS["eni"].isin
_TYPED = {"security_type": "common_stock"}


@pytest.mark.parametrize(
    ("instruments", "sums"),
    [
        # Apple gets 5 %-15 % from its weight
        ({APPLE: _TYPED, ENI: {"ticker": "ENI.MI", "bounds": [0.0, 0.3]}}, ("5%", "45%")),
        ({APPLE: _TYPED, ENI: {"ticker": "ENI.MI", "bounds": [0.97, 1.0]}}, ("102%", "115%")),
        # a fund that is not held takes no part
        (
            {
                APPLE: {"ticker": "AAPL", "bounds": [0.0, 0.2]},
                ENI: {"ticker": "ENI.MI", "bounds": [0.0, 0.3]},
                WORLD: {"ticker": "SWDA.MI", "bounds": [0.0, 1.0]},
            },
            ("0%", "50%"),
        ),
        # a money-market position is held at its weight, whatever its bounds
        (
            {
                APPLE: {"ticker": "AAPL", "bounds": [0.0, 1.0], "cash_like": True},
                ENI: {"ticker": "ENI.MI", "bounds": [0.0, 0.8]},
            },
            ("10%", "90%"),
        ),
    ],
)
def test_bounds_no_allocation_can_meet_are_refused_before_the_optimisers(
    instruments: dict[str, Any],
    sums: tuple[str, str],
    scenario: ReferenceScenario,
    openfigi: FakeOpenFigi,
    tmp_path: Path,
) -> None:
    config = _bounded(tmp_path, instruments)
    with pytest.raises(ConfigError) as caught:
        analyse(scenario, _apple_and_eni(tmp_path, scenario), config)
    text = str(caught.value)
    assert f"minimums sum to {sums[0]}, maximums to {sums[1]}" in text
    assert "AAPL" in text and "ENI.MI" in text and "SWDA.MI" not in text


@pytest.mark.parametrize("mode", ["fixed", "weight_pm_5", "weight_rel_30"])
def test_configured_and_inferred_bounds_that_leave_room_are_used_as_they_are(
    mode: str, scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    instruments = {APPLE: _TYPED, ENI: {"ticker": "ENI.MI", "bounds": [0.0, 0.9]}}
    config = _bounded(tmp_path, instruments, bounds_mode=mode)
    result = analyse(scenario, _apple_and_eni(tmp_path, scenario), config)
    if mode == "fixed":
        assert result.bounds["ENI.MI"] == (0.0, 0.9)
        assert result.bounds["AAPL"] == pytest.approx((0.05, 0.15), abs=1e-3)
    assert sum(result.mean_variance.weights.values()) == pytest.approx(1.0, abs=1e-3)


def test_a_typed_position_left_out_is_not_also_said_to_be_valued(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    apple, eni = STOCKS["apple"], STOCKS["eni"]
    path = _typed(
        tmp_path / "typed.csv",
        Row(apple.isin, "Apple", "10", "100"),
        Row(eni.isin, "Eni", "100", "10"),
        Row("IE0000000009", "Unknown fund", "10", "100"),  # no ticker
    )
    config = AppConfig.model_validate(
        {
            "portfolio": {"unknown_isin": "warn"},
            "instruments": {apple.isin: {"ticker": "GONE", "bounds": [0, 1]}},  # no prices
        }
    )
    result = analyse(scenario, path, config)
    assert result.tickers == ["ENI.MI"]
    costs = [d for d in result.diagnostics if d.code == "fund_valued_at_cost"]
    assert {d.context["isin"] for d in costs} == {apple.isin, "IE0000000009"}
    left = [
        d for d in result.diagnostics if d.code in ("fund_without_prices", "instrument_unresolved")
    ]
    assert len(left) == 2
    for language in ("it", "en"):
        text = _markdown(result, tmp_path, language)
        assert all(Translator(language).diagnostic(d) in text for d in left)
        assert not any(Translator(language).diagnostic(d) in text for d in costs)


def test_a_typed_dollar_stock_is_valued_with_the_rate_of_the_whole_analysis(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    # Yahoo has no EUR/USD, the ECB has: one rate for the value and for the models
    apple, eni = STOCKS["apple"], STOCKS["eni"]
    price = eur_last(scenario, apple)
    path = _typed(
        tmp_path / "typed.csv",
        Row(apple.isin, "Apple", "10", f"{price * 1.05:.2f}"),
        Row(eni.isin, "Eni", "100", "10"),
    )
    scenario.yahoo.unavailable.add("EURUSD=X")
    result = analyse(scenario, path)
    assert not result.diagnostics.has("fund_valued_at_cost_fx")
    assert result.values["AAPL"] == pytest.approx(10 * price, rel=2e-3)
    shares = {t: v / sum(result.values.values()) for t, v in result.values.items()}
    assert _bl_weights(result) == pytest.approx(shares, abs=1e-4)


# ------------------------------------------- rates that are wrong or too short
def _finite(result: PortfolioAnalysis) -> None:
    amounts = [result.total_value, result.portfolio_vol, *result.values.values()]
    amounts += [*_bl_weights(result).values(), *result.mean_variance.weights.values()]
    amounts += [*result.risk_decomposition["Risk_share"], *result.portfolio_value]
    amounts += [result.monte_carlo.parameters.mu_portfolio]
    amounts += [result.monte_carlo.parameters.sigma_portfolio]
    assert np.isfinite(np.array(amounts, dtype=float)).all()


@pytest.mark.parametrize("typed", [True, False])
def test_invalid_rates_leave_the_analysis_as_without_those_days(
    typed: bool, scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    config = AppConfig.model_validate({"sources": {"fx_from_ecb": False}})
    held = [STOCKS[name] for name in ("apple", "bp", "eni")]
    if typed:
        rows = [Row(s.isin, s.name, "100", "10") for s in held]
        path = _typed(tmp_path / "typed.csv", *rows)
    else:
        path = write_portfolio(
            tmp_path / "file.json", [stock_line(scenario, s, 1000.0) for s in held]
        )
    clean = {key: scenario.yahoo.daily(key) for key in ("EURUSD=X", "EURGBP=X")}
    bad_days = [-1, -200, -201, -900]
    for key, rate in clean.items():
        scenario.yahoo.extra[key] = rate.drop(rate.index[bad_days])
    expected = analyse(scenario, path, config)
    for key, rate in clean.items():
        broken = rate.copy()
        broken.iloc[bad_days] = [0.0, float("inf"), -1.0, 0.0]
        scenario.yahoo.extra[key] = broken
    result = analyse(scenario, path, config)
    _finite(result)
    assert result.values == pytest.approx(expected.values)
    assert _bl_weights(result) == pytest.approx(_bl_weights(expected))
    assert result.portfolio_vol == pytest.approx(expected.portfolio_vol)
    assert not result.diagnostics.has("fund_valued_at_cost_fx")


def _with_sterling(scenario: ReferenceScenario, rate: pd.Series | None) -> None:
    if rate is None:
        scenario.yahoo.unavailable.add("EURGBP=X")
    else:
        scenario.yahoo.extra["EURGBP=X"] = rate


def _bp_and_eni(tmp_path: Path, scenario: ReferenceScenario, *names: str) -> Path:
    lines = [stock_line(scenario, STOCKS[n], 2000.0) for n in names or ("bp", "eni", "apple")]
    return write_portfolio(tmp_path / "held.json", lines)


@pytest.mark.parametrize("days", [1, 3, 0])
def test_a_position_with_too_few_rates_is_left_out_and_the_rest_analysed(
    days: int, scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    path = _bp_and_eni(tmp_path, scenario)
    rate = scenario.yahoo.daily("EURGBP=X")
    if days:
        rate = rate.iloc[-days:]
    else:  # no overlap: the rates start when the prices have ended
        rate = rate.iloc[-5:].copy()
        prices = scenario.yahoo.daily("BP.L")
        scenario.yahoo.extra["BP.L"] = prices[prices.index < rate.index[0]]
    _with_sterling(scenario, rate)
    result = analyse(scenario, path)
    assert set(result.tickers) == {"ENI.MI", "AAPL"} == set(result.bounds) == set(result.values)
    assert result.left_out_value == pytest.approx(2000.0)
    assert result.total_value == pytest.approx(4000.0)
    assert result.full_history.months > 100
    # each is now half of the sleeve, and its inferred bounds follow
    for low, high in result.bounds.values():
        assert (low, high) == pytest.approx((0.45, 0.55), abs=1e-3)
    assert sum(result.mean_variance.weights.values()) == pytest.approx(1.0, abs=1e-3)
    _finite(result)
    [note] = [d for d in result.diagnostics if d.code == "fund_without_fx_history"]
    assert note.context["currency"] == "GBp" and note.context["days"] == days
    assert not result.diagnostics.has("fund_without_prices")
    for language in ("it", "en"):
        text = _markdown(result, tmp_path, language)
        assert Translator(language).diagnostic(note) in text.split("\n## ")[1]
        cut = [d for d in result.diagnostics if d.code == "fx_history_truncated"]
        assert not any(Translator(language).diagnostic(d) in text for d in cut)
    assert Translator("it").diagnostic(note) != note.message


@pytest.mark.parametrize("days", [40, 400])
def test_a_position_with_enough_rates_is_analysed(
    days: int, scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    path = _bp_and_eni(tmp_path, scenario)
    _with_sterling(scenario, scenario.yahoo.daily("EURGBP=X").iloc[-days:])
    result = analyse(scenario, path)
    assert "BP.L" in result.tickers and result.left_out_value == 0.0
    assert result.diagnostics.has("fx_history_truncated")
    _finite(result)


def test_without_any_rate_the_returns_stay_in_the_quoted_currency(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    path = _bp_and_eni(tmp_path, scenario)
    _with_sterling(scenario, None)
    result = analyse(scenario, path)
    assert "BP.L" in result.tickers and result.full_history.months > 100
    assert result.diagnostics.has("fx_rate_missing")
    assert not result.diagnostics.has("fund_without_fx_history")


@pytest.mark.parametrize(
    "proxies",
    [
        {"proxy": "ENI.MI"},
        {"proxy": "GONE", "proxy_fallback": "ENI.MI"},
        {"proxy": "VOD.L", "proxy_fallback": "ENI.MI"},  # itself short of rates
    ],
)
@pytest.mark.parametrize("days", [1, 3])
def test_a_proxy_extends_a_position_with_too_few_rates(
    proxies: dict[str, str],
    days: int,
    scenario: ReferenceScenario,
    openfigi: FakeOpenFigi,
    tmp_path: Path,
) -> None:
    path = _bp_and_eni(tmp_path, scenario)
    scenario.yahoo.extra["VOD.L"] = scenario.yahoo.daily("BP.L")
    scenario.yahoo.currencies["VOD.L"] = "GBp"
    _with_sterling(scenario, scenario.yahoo.daily("EURGBP=X").iloc[-days:])
    bp = {"ticker": "BP.L", "security_type": "common_stock", "bounds": [0.0, 1.0], **proxies}
    config = AppConfig.model_validate({"instruments": {STOCKS["bp"].isin: bp}})
    result = analyse(scenario, path, config)
    assert "BP.L" in result.tickers and result.left_out_value == 0.0
    assert result.full_history.months > 100
    _finite(result)


def test_configured_bounds_follow_a_position_left_out_for_its_rates(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    path = _bp_and_eni(tmp_path, scenario, "bp", "eni")
    _with_sterling(scenario, scenario.yahoo.daily("EURGBP=X").iloc[-3:])
    instruments = {
        STOCKS[n].isin: {"ticker": STOCKS[n].ticker, "bounds": [0.4, 0.6], **_TYPED}
        for n in ("bp", "eni")
    }
    result = analyse(scenario, path, _bounded(tmp_path, instruments))
    assert result.tickers == ["ENI.MI"]
    assert result.diagnostics.has("bounds_recomputed")
    assert result.bounds["ENI.MI"] == pytest.approx((0.95, 1.0))


def test_no_position_with_enough_rates_is_a_clear_error(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    path = _bp_and_eni(tmp_path, scenario, "bp")
    _with_sterling(scenario, scenario.yahoo.daily("EURGBP=X").iloc[-3:])
    with pytest.raises(ValueError, match="no usable price history for any fund") as caught:
        analyse(scenario, path)
    assert "3 days" in str(caught.value) and "GBp" in str(caught.value)


@pytest.mark.parametrize("shared", [3, 0, -30])
def test_too_short_a_common_history_is_said_before_the_optimisers(
    shared: int, scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    # each has prices enough, but they share few days, or none
    path = _bp_and_eni(tmp_path, scenario, "eni", "apple")
    days = scenario.yahoo.daily("ENI.MI").index
    prices = scenario.yahoo.daily("ENI.MI")
    scenario.yahoo.extra["ENI.MI"] = prices.iloc[:-100]
    apple = scenario.yahoo.daily("AAPL")
    scenario.yahoo.extra["AAPL"] = apple[apple.index >= days[-100 - shared]]
    with pytest.raises(ValueError, match="common history") as caught:
        analyse(scenario, path)
    text = str(caught.value)
    assert "ENI.MI" in text and "AAPL" in text


def test_prices_that_never_move_are_a_clear_error(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    path = _bp_and_eni(tmp_path, scenario, "eni")
    scenario.yahoo.extra["ENI.MI"] = scenario.yahoo.daily("ENI.MI") * 0.0 + 10.0
    with pytest.raises(ValueError, match="never change"):
        analyse(scenario, path)


# ---------------------------------- a configuration that outlives a position
_PARTIAL = {
    "type only": {"security_type": "common_stock"},
    "label and proxy only": {"label": "Sold", "proxy": "SWDA.MI"},
    "bounds only": {"bounds": [0.0, 0.5]},
    "explicit ticker": {"ticker": "AAPL", "bounds": [0.0, 0.5], "security_type": "common_stock"},
}


@pytest.mark.parametrize("entry", _PARTIAL.values(), ids=_PARTIAL)
def test_an_entry_for_a_stock_no_longer_held_is_ignored(
    entry: dict[str, Any], scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    settings = tmp_path / "config.yaml"
    settings.write_text(json.dumps({"instruments": {APPLE: entry}}))
    before = settings.read_text()
    held = _bp_and_eni(tmp_path, scenario, "eni", "bp")
    expected = analyse(scenario, held)
    openfigi.calls.clear()
    result = analyse(scenario, held, load_config(settings).config)
    assert result.tickers == expected.tickers and result.bounds == expected.bounds
    assert _bl_weights(result) == pytest.approx(_bl_weights(expected))
    assert not any(APPLE in str(body) for _, body, _ in openfigi.calls)
    assert settings.read_text() == before


def test_the_same_file_serves_before_and_after_a_sale(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    config = AppConfig.model_validate({"instruments": {APPLE: _TYPED}})
    before = analyse(scenario, _bp_and_eni(tmp_path, scenario, "apple", "eni"), config)
    assert before.stocks == {"AAPL", "ENI.MI"}  # held: its ticker is resolved
    after = analyse(scenario, _bp_and_eni(tmp_path, scenario, "eni"), config)
    assert after.tickers == ["ENI.MI"]


def test_a_held_stock_without_a_ticker_is_still_an_error(
    scenario: ReferenceScenario, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    install(monkeypatch, FakeOpenFigi(stock_listings(["eni"])))
    config = AppConfig.model_validate({"instruments": {APPLE: _TYPED}})
    path = _bp_and_eni(tmp_path, scenario, "apple", "eni")
    with pytest.raises(ValueError, match=f"{APPLE}: no ticker configured"):
        analyse(scenario, path, config)


@pytest.mark.parametrize("entry", [_TYPED, {"ticker": "AAPL", "bounds": [0, 1], **_TYPED}])
def test_references_to_a_stock_no_longer_held_are_dropped_and_said(
    entry: dict[str, Any], scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    config = AppConfig.model_validate(
        {
            "instruments": {APPLE: entry},
            "views": [{"asset": APPLE, "expected_return": 0.08}],
            "model": {"black_litterman": {"prior": "capm", "benchmark": APPLE}},
            "scenarios": {
                "core": [APPLE],
                "frontier": [{"name": "Back in", "sell": {"ENI.MI": 100}, "buy": {APPLE: 1}}],
            },
        }
    )
    result = analyse(scenario, _bp_and_eni(tmp_path, scenario, "eni", "bp"), config)
    notes = [
        d for d in result.diagnostics if d.code in ("bl_view_not_held", "bl_benchmark_not_held")
    ]
    assert len(notes) == 2
    [skipped] = [s for s in result.frontier.scenarios if s.name == "Back in"]
    assert skipped.metrics is None and "missing destination" in skipped.info
    for language in ("it", "en"):
        text = _markdown(result, tmp_path, language)
        assert all(Translator(language).diagnostic(d) in text for d in notes)
        assert all(Translator(language).diagnostic(d) != d.message for d in notes) or (
            language == "en"
        )


@pytest.mark.parametrize("old_first", [True, False])
def test_an_old_isin_with_the_same_ticker_does_not_replace_the_one_held(
    old_first: bool, scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    # after a corporate action the file can keep the entry of the former ISIN
    entries = [
        ("IT0000000015", {"ticker": "ENI.MI", "bounds": [0.0, 1.0], "label": "Old"}),
        (ENI, {"ticker": "ENI.MI", "bounds": [0.0, 1.0], **_TYPED}),
    ]
    config = AppConfig(
        instruments={i: InstrumentConfig(**e) for i, e in entries[:: 1 if old_first else -1]}
    )
    result = analyse(scenario, _bp_and_eni(tmp_path, scenario, "eni", "bp"), config)
    assert result.stocks == {"ENI.MI", "BP.L"}


@pytest.mark.parametrize("last", [0.0, -1.0])
def test_a_last_price_that_is_no_price_is_called_missing(
    last: float, scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    prices = scenario.yahoo.daily("ENI.MI")
    prices.iloc[-1] = last
    scenario.yahoo.extra["ENI.MI"] = prices
    eni = STOCKS["eni"]
    typed = _typed(tmp_path / "typed.csv", Row(eni.isin, "Eni", "10", "100"))
    with activate(scenario.yahoo, scenario.http):
        d = Diagnostics()
        valued = _value_from_market(load_portfolio(typed), AppConfig(), d)
    assert valued.positions[0].value == 1000.0
    assert d.codes() == ["fund_valued_at_cost"]  # not a matter of currency
    d = Diagnostics()
    fetcher = SeriesFetcher(("yahoo",), yahoo=YahooProvider(), stocks={"ENI.MI"})
    held = Portfolio.from_positions([valued.positions[0].with_type(InstrumentType.STOCK)])
    with activate(scenario.yahoo, scenario.http):
        _warn_not_converted(fetcher, held, {eni.isin: None}, {eni.isin: "ENI.MI"}, None, d)
    assert d.codes() == []
