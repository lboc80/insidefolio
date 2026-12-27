"""Single stocks from the portfolio file alone: the whole analysis, on the
reference scenario's fakes plus the stocks of :mod:`portfolio_xray.testing.stocks`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from portfolio_xray.config import AppConfig
from portfolio_xray.lookthrough.overlap import overlap_summary
from portfolio_xray.pipeline import PortfolioAnalysis, run_analysis
from portfolio_xray.portfolio.schema import InstrumentType
from portfolio_xray.prices.fx import SUBUNITS
from portfolio_xray.report.build import build_document
from portfolio_xray.report.i18n import Translator
from portfolio_xray.report.renderers.markdown import MarkdownOptions, MarkdownRenderer
from portfolio_xray.testing.fakes import activate
from portfolio_xray.testing.openfigi_fake import FakeOpenFigi, install
from portfolio_xray.testing.scenario import ReferenceScenario, reference_scenario
from portfolio_xray.testing.stocks import (
    STOCKS,
    Stock,
    add_stocks,
    etfcompare_holdings,
    stock_listings,
)
from portfolio_xray.web.manual import Row, check, to_csv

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
    currency = SUBUNITS.get(stock.currency, (stock.currency, 1.0))[0]
    return line(stock.isin, stock.name, value, quantity, price=stock.last, currency=currency)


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
    from portfolio_xray.report.build import _positions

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
