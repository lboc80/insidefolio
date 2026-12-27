"""Single shares from the portfolio file alone: the whole analysis, on the
reference scenario's fakes plus the stocks of :mod:`portfolio_xray.testing.stocks`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from portfolio_xray.config import AppConfig
from portfolio_xray.pipeline import PortfolioAnalysis, run_analysis
from portfolio_xray.portfolio.schema import InstrumentType
from portfolio_xray.testing.fakes import activate
from portfolio_xray.testing.openfigi_fake import FakeOpenFigi, install
from portfolio_xray.testing.scenario import ReferenceScenario, reference_scenario
from portfolio_xray.testing.stocks import STOCKS, add_stocks, stock_listings

_EXCHANGE_OF_SUFFIX = {".DE": "GY", ".MI": "IM"}
WORLD = "IE00B4L5Y983"
EM = "IE00BKM4GZ66"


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
    return scenario


@pytest.fixture
def openfigi(
    example_config: AppConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> FakeOpenFigi:
    monkeypatch.chdir(tmp_path)
    fake = FakeOpenFigi({**_fund_listings(example_config), **stock_listings()})
    install(monkeypatch, fake)
    return fake


def analyse(
    scenario: ReferenceScenario, path: Path, config: AppConfig | None = None
) -> PortfolioAnalysis:
    with activate(scenario.yahoo, scenario.http):
        return run_analysis(config or AppConfig(), path, as_of=scenario.as_of)


def mixed_portfolio(tmp_path: Path) -> Path:
    stocks = [line(s.isin, s.name, 2000.0) for s in STOCKS.values()]
    funds = [
        line(WORLD, "ISHARES CORE MSCI WORLD UCITS ETF", 30000.0),
        line(EM, "ISHARES CORE MSCI EM IMI UCITS ETF", 8000.0),
    ]
    return write_portfolio(tmp_path / "mixed.json", funds + stocks)


def test_shares_are_typed_and_never_asked_to_fund_sources(
    scenario: ReferenceScenario, openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    result = analyse(scenario, mixed_portfolio(tmp_path))
    kinds = {p.isin: p.instrument_type for p in result.portfolio.positions}
    stocks = [s for s in STOCKS.values() if s.isin in kinds]
    assert stocks and all(kinds[s.isin] is InstrumentType.STOCK for s in stocks)
    assert kinds[WORLD] is InstrumentType.FUND and kinds[EM] is InstrumentType.FUND
    asked = " ".join(url + json.dumps(params) for url, params in scenario.http.calls)
    for stock in STOCKS.values():
        assert stock.isin not in asked  # neither justETF nor etfcompare
    assert WORLD in asked
