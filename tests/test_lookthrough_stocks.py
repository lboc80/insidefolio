"""A single stock looked through as itself, and its cached Yahoo profile."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.lookthrough.aggregate import (
    FundInput,
    build_lookthrough,
    by_company,
    held_directly_and_in_funds,
)
from portfolio_xray.lookthrough.fetch import FundHoldings
from portfolio_xray.lookthrough.stocks import (
    CachedProfiles,
    StockProfile,
    country_of_isin,
    stock_holdings,
    yahoo_profile,
)


def test_country_of_isin() -> None:
    assert country_of_isin("US0378331005") == "United States"
    assert country_of_isin("GB0007980591") == "United Kingdom"
    assert country_of_isin("CH0038863350") == "Switzerland"
    assert country_of_isin("XS0000000019") == "n/a"


def test_a_stock_is_one_row_with_its_profile() -> None:
    d = Diagnostics()
    profile = StockProfile("Apple Inc.", "United States", "Technology")
    held = stock_holdings("AAPL", "US0378331005", "APPLE INC", profile, d)
    assert held.frame is not None
    row = held.frame.iloc[0].to_dict()
    assert row == {
        "name": "Apple Inc.",
        "isin": "US0378331005",
        "country": "United States",
        "sector": "Information Technology",
        "weight": 100.0,
        "residual": False,
    }
    assert held.note == "single stock" and held.origin == "stock"
    assert not list(d)


def test_an_adr_without_a_profile_gets_the_country_of_its_isin() -> None:
    d = Diagnostics()
    held = stock_holdings("TSM", "US8740391003", "TAIWAN SEMICONDUCTOR-SP ADR", None, d)
    assert held.frame is not None
    row = held.frame.iloc[0]
    assert (row["name"], row["country"], row["sector"]) == (
        "TAIWAN SEMICONDUCTOR-SP ADR",
        "United States",
        "n/a",
    )
    assert d.codes() == ["lookthrough_stock_country_estimated", "lookthrough_stock_sector_missing"]
    assert d[0].severity == "warning"


def test_profiles_are_cached_and_failures_are_not(tmp_path: Path) -> None:
    asked: list[str] = []
    answers = {"AAPL": StockProfile("Apple Inc.", "United States", "Technology")}

    def fetch(ticker: str) -> StockProfile | None:
        asked.append(ticker)
        return answers.get(ticker)

    clock = [datetime(2026, 1, 1)]
    path = tmp_path / "stocks.json"
    profiles = CachedProfiles(path, 7, fetch, now=lambda: clock[0])
    assert profiles("US0378331005", ["AAPL"]) == answers["AAPL"]
    assert profiles("GB0007980591", ["BP.L"]) is None  # not answered: not stored

    again = CachedProfiles(path, 7, fetch, now=lambda: clock[0])
    assert again("US0378331005", ["AAPL"]) == answers["AAPL"]
    again("GB0007980591", ["BP.L"])
    assert asked == ["AAPL", "BP.L", "BP.L"]

    clock[0] += timedelta(days=8)  # expired
    CachedProfiles(path, 7, fetch, now=lambda: clock[0])("US0378331005", ["AAPL"])
    assert asked[-1] == "AAPL" and len(asked) == 4


def test_the_other_listings_are_asked_until_one_has_country_and_sector(tmp_path: Path) -> None:
    answers = {
        "1AAPL.MI": StockProfile("Apple Inc.", None, None),
        "AAPL": StockProfile("Apple Inc.", "United States", "Technology"),
    }
    profiles = CachedProfiles(tmp_path / "stocks.json", 7, answers.get)
    assert profiles("US0378331005", ["1AAPL.MI", "AAPL"]) == answers["AAPL"]


def test_a_broken_cache_entry_is_asked_again(tmp_path: Path) -> None:
    path = tmp_path / "stocks.json"
    path.write_text('{"US0378331005": {"stored_at": "yesterday", "profile": {}}}', encoding="utf-8")
    answer = StockProfile("Apple Inc.", "United States", "Technology")
    assert CachedProfiles(path, 7, lambda ticker: answer)("US0378331005", ["AAPL"]) == answer


def test_a_yahoo_profile_that_is_not_a_mapping_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    import yfinance as yf

    class Odd:
        def __init__(self, ticker: str) -> None:
            self.info = None

    monkeypatch.setattr(yf, "Ticker", Odd)
    assert yahoo_profile("AAPL") is None


def _fund(ticker: str, value: float, rows: list[tuple[str, str, float]]) -> FundInput:
    frame = pd.DataFrame(
        [
            {"name": n, "isin": i, "country": "United States", "sector": "x", "weight": w}
            for n, i, w in rows
        ]
    )
    frame["residual"] = False
    return FundInput(ticker, value, FundHoldings(frame, "test", None, "direct", "download"))


def test_companies_held_directly_and_in_funds() -> None:
    apple = ("APPLE INC", "US0378331005", 60.0)
    msft = ("MICROSOFT CORP", "US5949181045", 40.0)
    rows, _ = build_lookthrough(
        [
            _fund("SWDA.MI", 1000.0, [apple, msft]),
            _fund("CSPX.MI", 500.0, [apple, msft]),
            _fund("AAPL", 300.0, [("Apple Inc.", "US0378331005", 100.0)]),
            _fund("ENI.MI", 200.0, [("Eni S.p.A.", "IT0003132476", 100.0)]),
        ]
    )
    out = held_directly_and_in_funds(rows, {"AAPL", "ENI.MI"})
    assert list(out["direct"]) == [300.0]
    assert list(out["in_funds"]) == [900.0]
    assert list(out["funds"]) == ["CSPX, SWDA"]
    assert list(out["company"]) == ["Apple Inc."]  # the stock's own name
    assert held_directly_and_in_funds(rows, set()).empty
    # Eni alone, in no fund: nothing held both ways
    assert held_directly_and_in_funds(rows[rows["fund"] != "AAPL"], {"ENI.MI"}).empty
    companies = by_company(rows, {"AAPL", "ENI.MI"}).set_index("company")
    assert companies.loc["Apple Inc.", "value"] == 1200.0
    # without the stocks the funds' more frequent spelling wins
    assert "Apple Inc" in set(by_company(rows)["company"])
