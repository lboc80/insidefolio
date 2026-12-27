"""Single stocks are recognised from OpenFIGI, priced on their home exchange
and kept away from the fund-only sources (justETF, etfcompare)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from portfolio_xray.config.models import AppConfig, InstrumentConfig, OpenFigiConfig
from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.instruments import exchanges
from portfolio_xray.instruments.resolver import (
    DEFAULT_PREFERRED_EXCHANGES,
    IsinResolver,
    types_from_config,
)
from portfolio_xray.portfolio.aggregate import classify
from portfolio_xray.portfolio.infer import complete_config
from portfolio_xray.portfolio.schema import InstrumentType, Portfolio, Position
from portfolio_xray.testing.openfigi_fake import FakeOpenFigi, install
from portfolio_xray.testing.stocks import STOCKS, stock_listings
from portfolio_xray.web.manual import Row, to_csv

APPLE = STOCKS["apple"].isin
FUND = "IE0000000009"


def _listing(code: str, ticker: str, name: str, kind: str) -> dict[str, str]:
    return {
        "exchCode": code,
        "ticker": ticker,
        "name": name,
        "marketSector": "Equity",
        "securityType": kind,
        "securityType2": kind,
    }


def make(listings: dict[str, Any], monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> IsinResolver:
    fake = FakeOpenFigi(listings)
    install(monkeypatch, fake)
    kwargs.setdefault("environ", {})
    kwargs.setdefault("diagnostics", Diagnostics())
    return IsinResolver(OpenFigiConfig(), **kwargs)


# --------------------------------------------------------------- symbols
@pytest.mark.parametrize(
    ("symbol", "code", "name", "expected"),
    [
        ("BRK/B", "US", "BERKSHIRE HATHAWAY INC-CL B", "BRK-B"),
        ("BP/", "LN", "BP PLC", "BP.L"),
        ("BT/A", "LN", "BT GROUP PLC", "BT-A.L"),
        ("ERICB", "SS", "ERICSSON LM-B SHS", "ERIC-B.ST"),
        ("NOVOB", "DC", "NOVO NORDISK A/S-B", "NOVO-B.CO"),
        ("SEBA", "SS", "SKANDINAVISKA ENSKILDA BAN-A", "SEB-A.ST"),
        # no class in the name: the last letter is part of the symbol
        ("SAND", "SS", "SANDVIK AB", "SAND.ST"),
        ("DANSKE", "DC", "DANSKE BANK A/S", "DANSKE.CO"),
        ("SAN", "SM", "BANCO SANTANDER SA", "SAN.MC"),
        ("7203", "JT", "TOYOTA MOTOR CORP", "7203.T"),
        ("RY", "CT", "ROYAL BANK OF CANADA", "RY.TO"),
        ("KBC", "BB", "KBC GROUP NV", "KBC.BR"),
        ("EDP", "PL", "EDP SA", "EDP.LS"),
        ("VOE", "AV", "VOESTALPINE AG", "VOE.VI"),
        ("NOKIA", "FH", "NOKIA OYJ", "NOKIA.HE"),
        ("EQNR", "NO", "EQUINOR ASA", "EQNR.OL"),
        ("X", "ZZ", "UNKNOWN EXCHANGE", None),
    ],
)
def test_openfigi_symbols_become_yahoo_tickers(
    symbol: str, code: str, name: str, expected: str | None
) -> None:
    assert exchanges.yahoo_symbol(symbol, code, name) == expected


def test_new_exchanges_do_not_change_the_order_for_funds() -> None:
    added = {"SM", "BB", "PL", "AV", "FH", "SS", "DC", "NO", "CT", "JT", "UA"}
    assert not added & set(DEFAULT_PREFERRED_EXCHANGES)
    assert added <= set(exchanges.EXCHANGE_CODE_TO_SUFFIX)


# -------------------------------------------------------------- resolver
def test_a_stock_is_typed_and_priced_on_its_home_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = make(stock_listings(), monkeypatch)
    tickers = resolver.resolve_many(s.isin for s in STOCKS.values())
    assert tickers == {s.isin: s.ticker for s in STOCKS.values()}
    assert set(resolver.security_types.values()) == {"common_stock"}
    # Apple listed in Milan too: AAPL, with the other listings to fall back on
    assert resolver.alternatives[APPLE][0] == "1AAPL.MI"
    assert "AAPL" not in resolver.alternatives[APPLE]


def test_a_foreign_stock_skips_the_over_the_counter_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # not listed at home: a real US exchange beats Xetra, the OTC quote never wins
    otc = {"XS0000000001": [_listing("US", "OTCQF", "FOREIGN CO", "Common Stock")]}
    otc["XS0000000001"].append(_listing("GY", "FCO", "FOREIGN CO", "Common Stock"))
    dual = {"XS0000000019": [_listing("GY", "DUAL", "DUAL CO", "Common Stock")]}
    dual["XS0000000019"].append(_listing("UN", "DUAL", "DUAL CO", "Common Stock"))
    resolver = make({**otc, **dual}, monkeypatch)
    assert resolver.resolve_many(["XS0000000001", "XS0000000019"]) == {
        "XS0000000001": "FCO.DE",
        "XS0000000019": "DUAL",
    }


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("Preference", "preferred"),
        ("Depositary Receipt", "adr"),
        ("REIT", "reit"),
        ("Mutual Fund", "fund"),
    ],
)
def test_security_types(kind: str, expected: str, monkeypatch: pytest.MonkeyPatch) -> None:
    isin = "US0000000001"
    resolver = make({isin: [_listing("US", "XYZ", "XYZ", kind)]}, monkeypatch)
    resolver.resolve(isin)
    assert resolver.security_types[isin] == expected


def test_a_fund_keeps_the_usual_order_and_no_alternatives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listings = [
        _listing("US", "OTCF", "WORLD ETF", "Mutual Fund"),
        _listing("GY", "EUNL", "WORLD ETF", "Mutual Fund"),
        _listing("IM", "SWDA", "WORLD ETF", "Mutual Fund"),
    ]
    resolver = make({FUND: listings}, monkeypatch)
    assert resolver.resolve(FUND) == "SWDA.MI"
    assert resolver.security_types[FUND] == "fund"
    assert FUND not in resolver.alternatives


def test_listings_that_disagree_are_not_a_share(monkeypatch: pytest.MonkeyPatch) -> None:
    listings = [
        _listing("US", "ABC", "ABC", "Common Stock"),
        _listing("UN", "ABC", "ABC", "Depositary Receipt"),
    ]
    resolver = make({"US0000000001": listings}, monkeypatch)
    resolver.resolve("US0000000001")
    assert resolver.security_types["US0000000001"] is None


def test_the_type_is_cached_with_the_ticker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = tmp_path / "tickers.json"
    make(stock_listings(["apple"]), monkeypatch, cache_file=cache).resolve(APPLE)
    entry = json.loads(cache.read_text(encoding="utf-8"))[APPLE]
    assert entry["ticker"] == "AAPL" and entry["type"] == "common_stock"
    assert "1AAPL.MI" in entry["alternatives"]

    again = make({}, monkeypatch, cache_file=cache)
    assert again.resolve(APPLE) == "AAPL"
    assert again.security_types[APPLE] == "common_stock"
    assert again.alternatives[APPLE] == entry["alternatives"]


def test_an_old_cache_entry_is_asked_again_for_its_type(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = tmp_path / "tickers.json"
    bond = "IT0000000015"
    cache.write_text(
        json.dumps({APPLE: "1AAPL.MI", FUND: "SWDA.MI", bond: "bond:BTPS 3 08/01/29"}),
        encoding="utf-8",
    )
    fund = [_listing("IM", "SWDA", "WORLD ETF", "Mutual Fund")]
    resolver = make({**stock_listings(["apple"]), FUND: fund}, monkeypatch, cache_file=cache)
    assert resolver.resolve_many([APPLE, FUND, bond]) == {
        APPLE: "AAPL",
        FUND: "SWDA.MI",
        bond: None,
    }
    assert resolver.security_types == {APPLE: "common_stock", FUND: "fund"}
    assert resolver.bonds == {bond: "BTPS 3 08/01/29"}
    stored = json.loads(cache.read_text(encoding="utf-8"))
    assert stored[FUND] == {"ticker": "SWDA.MI", "type": "fund"}
    assert stored[bond] == "bond:BTPS 3 08/01/29"

    # asked once: the next run reads the type from the file
    again = make({}, monkeypatch, cache_file=cache)
    again.resolve_many([APPLE, FUND])
    assert again.security_types == {APPLE: "common_stock", FUND: "fund"}


@pytest.mark.parametrize("status", [429, 500])
def test_an_old_cache_entry_still_works_when_openfigi_is_down(
    status: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = tmp_path / "tickers.json"
    cache.write_text(json.dumps({FUND: "SWDA.MI"}), encoding="utf-8")
    fake = FakeOpenFigi({}, status_code=status)
    install(monkeypatch, fake)
    resolver = IsinResolver(OpenFigiConfig(), cache_file=cache, environ={})
    assert resolver.resolve(FUND) == "SWDA.MI"
    assert FUND not in resolver.security_types
    # not rewritten: it is asked again next time
    assert json.loads(cache.read_text(encoding="utf-8")) == {FUND: "SWDA.MI"}


def test_an_old_cache_entry_openfigi_no_longer_knows_keeps_its_ticker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = tmp_path / "tickers.json"
    cache.write_text(json.dumps({FUND: "SWDA.MI"}), encoding="utf-8")
    resolver = make({}, monkeypatch, cache_file=cache)
    assert resolver.resolve(FUND) == "SWDA.MI"
    assert json.loads(cache.read_text(encoding="utf-8")) == {
        FUND: {"ticker": "SWDA.MI", "type": None}
    }


def test_unreadable_cache_entries_are_dropped_one_by_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = tmp_path / "tickers.json"
    entries = {
        FUND: {"ticker": "SWDA.MI", "type": "fund"},
        APPLE: {"ticker": "AAPL", "type": "spaceship"},
        "US0000000001": 42,
    }
    cache.write_text(json.dumps(entries), encoding="utf-8")
    resolver = make(stock_listings(["apple"]), monkeypatch, cache_file=cache)
    assert resolver.resolve_many([FUND, APPLE, "US0000000001"]) == {
        FUND: "SWDA.MI",
        APPLE: "AAPL",
        "US0000000001": None,
    }
    assert resolver.security_types[APPLE] == "common_stock"


def test_with_openfigi_disabled_an_old_entry_is_used_as_it_is(tmp_path: Path) -> None:
    cache = tmp_path / "tickers.json"
    cache.write_text(json.dumps({FUND: "SWDA.MI"}), encoding="utf-8")
    resolver = IsinResolver(OpenFigiConfig(enabled=False), cache_file=cache, environ={})
    assert resolver.resolve(FUND) == "SWDA.MI"


# ------------------------------------------------------- inference, classify
def _portfolio(*isins: tuple[str, str, float]) -> Portfolio:
    return Portfolio.from_positions(
        [Position(isin=i, name=n, quantity=10, value=v) for i, n, v in isins],
        extraction_date=datetime(2026, 1, 1),
    )


def _resolver(listings: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> IsinResolver:
    return make(listings, monkeypatch)


def test_stocks_are_inferred_without_fund_facts_and_classified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fund = [_listing("GY", "WRLD", "WORLD ETF", "Mutual Fund")]
    listings = {**stock_listings(["apple", "bp"]), FUND: fund}
    portfolio = _portfolio(
        (APPLE, "APPLE INC", 2000.0),
        (STOCKS["bp"].isin, "BP PLC", 1000.0),
        (FUND, "WORLD ETF", 7000.0),
    )
    asked: list[str] = []

    def facts(isin: str) -> None:
        asked.append(isin)

    diag = Diagnostics()
    config = complete_config(
        AppConfig(), portfolio, _resolver(listings, monkeypatch), diag, facts=facts
    )
    apple = config.instruments[APPLE]
    assert apple.ticker == "AAPL" and apple.security_type == "common_stock"
    assert apple.ticker_alternatives[0] == "1AAPL.MI"
    assert apple.is_stock and not apple.cash_like and apple.proxy is None
    assert config.instruments[STOCKS["bp"].isin].ticker == "BP.L"
    assert config.instruments[FUND].security_type == "fund"
    assert asked == [FUND]  # etfcompare is asked about the fund only
    notes = [d.message for d in diag if d.code == "instrument_inferred"]
    assert any(APPLE in m and "single stock" in m for m in notes)

    typed = classify(portfolio, config)
    kinds = {p.isin: p.instrument_type for p in typed}
    assert kinds == {
        APPLE: InstrumentType.STOCK,
        STOCKS["bp"].isin: InstrumentType.STOCK,
        FUND: InstrumentType.FUND,
    }
    assert {p.isin for p in typed.funds} == set(kinds)  # all in the optimised sleeve


def test_a_configured_instrument_stays_as_the_user_wrote_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    portfolio = _portfolio((APPLE, "APPLE INC", 1000.0), (STOCKS["eni"].isin, "ENI SPA", 500.0))
    configured = AppConfig(
        instruments={
            # a ticker but no type: a fund, as before, and no request is made
            APPLE: InstrumentConfig(ticker="1AAPL.MI", bounds=(0.0, 1.0)),
            # an explicit type and ticker
            STOCKS["eni"].isin: InstrumentConfig(
                ticker="ENI.DE", security_type="common_stock", bounds=(0.0, 1.0)
            ),
        }
    )
    fake = FakeOpenFigi(stock_listings())
    install(monkeypatch, fake)
    resolver = IsinResolver(OpenFigiConfig(), environ={})
    config = complete_config(configured, portfolio, resolver, Diagnostics())
    assert config is configured and not fake.calls
    kinds = {p.isin: p.instrument_type for p in classify(portfolio, config)}
    assert kinds == {APPLE: InstrumentType.FUND, STOCKS["eni"].isin: InstrumentType.STOCK}


def test_a_configured_type_wins_over_openfigi(monkeypatch: pytest.MonkeyPatch) -> None:
    portfolio = _portfolio((APPLE, "APPLE INC", 1000.0))
    configured = AppConfig(instruments={APPLE: InstrumentConfig(security_type="fund")})
    resolver = make(stock_listings(["apple"]), monkeypatch, types=types_from_config(configured))
    config = complete_config(configured, portfolio, resolver, Diagnostics())
    apple = config.instruments[APPLE]
    # the listing too is the one of a fund: Milan, not the home exchange
    assert apple.ticker == "1AAPL.MI" and apple.security_type == "fund"
    assert classify(portfolio, config).positions[0].instrument_type is InstrumentType.FUND


def test_a_configured_instrument_without_ticker_or_type_gets_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    portfolio = _portfolio((APPLE, "APPLE INC", 1000.0))
    configured = AppConfig(instruments={APPLE: InstrumentConfig(label="Apple")})
    config = complete_config(
        configured, portfolio, _resolver(stock_listings(["apple"]), monkeypatch), Diagnostics()
    )
    apple = config.instruments[APPLE]
    assert (apple.ticker, apple.security_type, apple.label) == ("AAPL", "common_stock", "Apple")
    assert apple.ticker_alternatives  # the other listings, for when AAPL has no prices


# --------------------------------------------------------------- unknown types
ODD = "US0000000001"


def _odd(*kinds: str, sector: str = "Equity") -> list[dict[str, str]]:
    return [
        {**_listing(code, "ABC", "ABC CORP", kind), "marketSector": sector}
        for code, kind in zip(("US", "UN", "UW"), kinds, strict=False)
    ]


def _complete(
    listings: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    configured: AppConfig | None = None,
    **kwargs: Any,
) -> tuple[AppConfig, Diagnostics]:
    diag = Diagnostics()
    resolver = make({ODD: listings}, monkeypatch, diagnostics=diag, **kwargs)
    portfolio = _portfolio((ODD, "ABC CORP", 1000.0))
    config = complete_config(configured or AppConfig(), portfolio, resolver, diag)
    return config, diag


@pytest.mark.parametrize(
    "kinds",
    [("Common Stock", "Depositary Receipt"), ("Unit",), ("Closed-End Fund", "Closed-End Fund")],
)
def test_an_unknown_or_disagreeing_type_is_a_fund_with_a_warning(
    kinds: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    config, diag = _complete(_odd(*kinds), monkeypatch)
    assert not config.instruments[ODD].is_stock
    [warning] = [d for d in diag if d.code == "security_type_unknown"]
    assert warning.severity == "warning"
    assert warning.context["types"] == sorted(set(kinds))
    assert "security_type" in warning.message


def test_a_known_type_or_no_type_at_all_says_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    for listings in (_odd("Mutual Fund"), [{"exchCode": "US", "ticker": "ABC"}]):
        _, diag = _complete(listings, monkeypatch)
        assert not diag.has("security_type_unknown")


def test_a_commodity_line_beside_the_fund_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Xetra-Gold: an ETP listing and a spot commodity line
    listings = [*_odd("Mutual Fund"), *_odd("Comdty", sector="Comdty")]
    _, diag = _complete(listings, monkeypatch)
    assert not diag.has("security_type_unknown")


def test_a_configured_type_silences_the_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    configured = AppConfig(instruments={ODD: InstrumentConfig(security_type="common_stock")})
    config, diag = _complete(_odd("Unit"), monkeypatch, configured)
    assert config.instruments[ODD].is_stock
    assert not diag.has("security_type_unknown")


def test_the_unknown_type_is_remembered_in_the_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = tmp_path / "tickers.json"
    _complete(_odd("Unit"), monkeypatch, cache_file=cache)
    _, diag = _complete([], monkeypatch, cache_file=cache)  # from the cache only
    assert diag.has("security_type_unknown")


# ------------------------------------------- the configured type comes first
BERKSHIRE = STOCKS["berkshire"].isin
NESTLE = STOCKS["nestle"].isin


def _retyped(name: str, kind: str = "Unit") -> dict[str, Any]:
    """The listings of a stock whose OpenFIGI type is ``kind``."""
    stock = STOCKS[name]
    return {stock.isin: [{**e, "securityType2": kind} for e in stock.figi]}


def test_a_configured_stock_is_listed_by_the_rules_of_stocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    only_us = {BERKSHIRE: [e for e in _retyped("berkshire")[BERKSHIRE] if e["exchCode"] == "US"]}
    resolver = make(only_us, monkeypatch, types={BERKSHIRE: "common_stock"})
    assert resolver.resolve(BERKSHIRE) == "BRK-B"  # not BRK/B

    # home exchange first, the other listings of the ISIN after it
    listings = {**_retyped("berkshire"), **_retyped("nestle")}
    types = {BERKSHIRE: "common_stock", NESTLE: "common_stock"}
    resolver = make(listings, monkeypatch, types=types)
    assert resolver.resolve_many([BERKSHIRE, NESTLE]) == {
        BERKSHIRE: "BRK-B",
        NESTLE: "NESN.SW",
    }
    assert resolver.alternatives[BERKSHIRE] == ["BRYN.DE"]
    assert "NESR.DE" in resolver.alternatives[NESTLE]


def test_a_configured_fund_is_listed_by_the_rules_of_funds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = make(stock_listings(["apple"]), monkeypatch, types={APPLE: "fund"})
    assert resolver.resolve(APPLE) == "1AAPL.MI"  # the preferred exchanges, Milan first
    assert not resolver.alternatives


def test_the_cache_follows_the_configured_type(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = tmp_path / "tickers.json"
    listings = _retyped("nestle")
    as_fund = make(listings, monkeypatch, cache_file=cache).resolve(NESTLE)
    assert as_fund == "NESR.DE"

    # the type is configured after the cache was filled: chosen again, once
    typed = {"types": {NESTLE: "common_stock"}}
    assert make(listings, monkeypatch, cache_file=cache, **typed).resolve(NESTLE) == "NESN.SW"
    again = make({}, monkeypatch, cache_file=cache, **typed)
    assert again.resolve(NESTLE) == "NESN.SW" and again.alternatives[NESTLE]
    # another type of stock follows the same rules: nothing to ask
    adr = make({}, monkeypatch, cache_file=cache, types={NESTLE: "adr"})
    assert adr.resolve(NESTLE) == "NESN.SW"

    # ... and once the entry is removed, the type is unknown again
    back = make(listings, monkeypatch, cache_file=cache)
    assert back.resolve(NESTLE) == "NESR.DE"
    assert back.unknown_types[NESTLE] == ["Unit"] and not back.alternatives


@pytest.mark.parametrize("down", ["http", "unknown", "disabled"])
def test_without_an_answer_the_cached_ticker_stands(
    down: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = tmp_path / "tickers.json"
    make(_retyped("nestle"), monkeypatch, cache_file=cache).resolve(NESTLE)
    before = cache.read_text(encoding="utf-8")
    install(monkeypatch, FakeOpenFigi({}, status_code=500 if down == "http" else 200))
    resolver = IsinResolver(
        OpenFigiConfig(enabled=down != "disabled"),
        cache_file=cache,
        environ={},
        types={NESTLE: "common_stock"},
    )
    assert resolver.resolve(NESTLE) == "NESR.DE"
    assert cache.read_text(encoding="utf-8") == before  # asked again next time


def test_an_explicit_ticker_wins_over_the_type(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeOpenFigi(_retyped("nestle"))
    install(monkeypatch, fake)
    resolver = IsinResolver(
        OpenFigiConfig(), {NESTLE: "NESR.DE"}, environ={}, types={NESTLE: "common_stock"}
    )
    assert resolver.resolve(NESTLE) == "NESR.DE" and not fake.calls


@pytest.mark.parametrize(
    ("name", "kind", "configured", "stock"),
    [
        ("nestle", "Unit", InstrumentConfig(security_type="common_stock"), True),
        ("nestle", "Common Stock", InstrumentConfig(label="Nestle"), True),
        ("apple", "Common Stock", InstrumentConfig(security_type="fund"), False),
    ],
)
def test_the_value_and_the_analysis_use_the_same_listing(
    name: str,
    kind: str,
    configured: InstrumentConfig,
    stock: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from portfolio_xray import pipeline
    from portfolio_xray.testing.fakes import activate
    from portfolio_xray.testing.scenario import reference_scenario
    from portfolio_xray.testing.stocks import add_stocks

    monkeypatch.chdir(tmp_path)
    install(monkeypatch, FakeOpenFigi(_retyped(name, kind)))
    isin = STOCKS[name].isin
    path = tmp_path / "typed.csv"
    path.write_text(to_csv([Row(isin, "X", "10", "50")]), encoding="utf-8")
    built: list[InstrumentConfig] = []
    build = pipeline._build_sources

    def spy(config: AppConfig, *args: Any) -> Any:
        built.append(config.instruments[isin])
        return build(config, *args)

    monkeypatch.setattr(pipeline, "_build_sources", spy)
    scenario = reference_scenario()
    add_stocks(scenario.yahoo)
    with activate(scenario.yahoo, scenario.http):
        _, config = pipeline.infer_configuration(
            AppConfig(instruments={isin: configured}), path, Diagnostics()
        )
    [valued], analysed = built, config.instruments[isin]
    assert valued.is_stock is analysed.is_stock is stock
    assert valued.ticker == analysed.ticker
    assert valued.ticker_alternatives == analysed.ticker_alternatives
