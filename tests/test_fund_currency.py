"""The currency a fund is exposed to when it is not an equity fund, or is
hedged: read from what the fund says of itself, not from its quote."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from portfolio_xray.config.models import AppConfig, InstrumentConfig
from portfolio_xray.diagnostics import Diagnostic, Diagnostics
from portfolio_xray.instruments.currency import FundCurrency, fund_currency
from portfolio_xray.lookthrough.aggregate import FundInput
from portfolio_xray.lookthrough.fetch import FundHoldings
from portfolio_xray.pipeline import _currency_map
from portfolio_xray.report.i18n import Translator

GOLD = "IE00B4ND3602"
BONDS = "IE00B3F81R35"
HEDGED_BONDS = "IE00BDBRDM35"
HEDGED_EQUITY = "IE00B3ZW0K18"
CASH = "LU0290358497"
LEFT = "IE00B1FZS798"


# ---------------------------------------------------------- fund_currency()
@pytest.mark.parametrize(
    ("name", "focus", "asset_class", "expected"),
    [
        ("iShares $ Treasury Bond 7-10yr", "Bonds, USD, Government", "bond", ("USD", "focus")),
        ("Some Bond Fund", "Bonds, EUR, Corporate", "bond", ("EUR", "focus")),
        ("Xtrackers II Global Aggregate", "Bonds, World, Aggregate", "bond", None),
        ("iShares Physical Gold ETC", "Precious Metals, Gold", "commodity", ("USD", "commodity")),
        ("Broad Commodities", None, "commodity", ("USD", "commodity")),
        (
            "iShares Global Aggregate Bond EUR Hedged (Dist)",
            "Bonds, World",
            "bond",
            ("EUR", "hedged"),
        ),
        (
            "iShares S&P 500 EUR Hedged UCITS ETF (Acc)",
            "Equity, United States",
            None,
            ("EUR", "hedged"),
        ),
        ("Xtrackers MSCI World UCITS ETF 2C - EUR-Hdg", None, None, ("EUR", "hedged")),
        ("Fund hedged to GBP", None, None, ("GBP", "hedged")),
        ("Vanguard FTSE All-World UCITS ETF (USD) Accumulating", "Equity, World", None, None),
    ],
)
def test_the_currency_a_fund_describes_itself_in(
    name: str, focus: str | None, asset_class: str | None, expected: tuple[str, str] | None
) -> None:
    got = fund_currency((name,), focus, asset_class)
    assert got == (None if expected is None else FundCurrency(*expected))  # type: ignore[arg-type]


def test_a_money_market_fund_is_in_the_currency_of_its_focus() -> None:
    got = fund_currency(("Xtrackers II EUR Overnight Rate Swap",), "Money Market, EUR", None, True)
    assert got == FundCurrency("EUR", "focus")


# ------------------------------------------------------------ the pipeline
def _config() -> AppConfig:
    return AppConfig(
        instruments={
            GOLD: InstrumentConfig(ticker="SGLN.MI", asset_class="commodity"),
            BONDS: InstrumentConfig(
                ticker="IBTM.MI", asset_class="bond", focus="Bonds, USD, Government"
            ),
            HEDGED_BONDS: InstrumentConfig(
                ticker="AGGH.MI", asset_class="bond", focus="Bonds, USD, Government"
            ),
            HEDGED_EQUITY: InstrumentConfig(ticker="IUSE.MI"),
            CASH: InstrumentConfig(ticker="XEON.MI", cash_like=True, focus="Money Market, EUR"),
            LEFT: InstrumentConfig(
                ticker="LEFT.MI",
                asset_class="bond",
                focus="Bonds, USD, Government",
                currency_exposure={"JPY": 1.0},
            ),
        }
    )


NAMES = {
    GOLD: "iShares Physical Gold ETC",
    BONDS: "iShares $ Treasury Bond 7-10yr UCITS ETF",
    HEDGED_BONDS: "iShares $ Treasury Bond 7-10yr UCITS ETF EUR Hedged (Dist)",
    HEDGED_EQUITY: "iShares S&P 500 EUR Hedged UCITS ETF (Acc)",
    CASH: "Xtrackers II EUR Overnight Rate Swap UCITS ETF",
    LEFT: "Some bond fund described by hand",
}


def _us_holdings(ticker: str) -> FundInput:
    frame = pd.DataFrame({"name": ["Apple"], "isin": ["US0378331005"], "weight": [1.0]}).assign(
        country="United States", sector="Technology", residual=False
    )
    return FundInput(ticker, 1000.0, FundHoldings(frame, "test", None, "", "download"))


@pytest.fixture
def mapped() -> tuple[dict[str, dict[str, float]], Diagnostics]:
    config = _config()
    isin_by_ticker = {c.ticker: i for i, c in config.instruments.items() if c.ticker}
    diag = Diagnostics()
    out = _currency_map(
        config,
        list(isin_by_ticker),
        isin_by_ticker,
        [_us_holdings("IUSE.MI")],
        diag,
        NAMES,
    )
    return out, diag


def test_non_equity_funds_are_not_in_their_quote_currency(
    mapped: tuple[dict[str, dict[str, float]], Diagnostics],
) -> None:
    out, _diag = mapped
    assert out["SGLN.MI"] == {"USD": 1.0}  # gold quoted in euro
    assert out["IBTM.MI"] == {"USD": 1.0}  # US treasuries quoted in euro
    assert out["XEON.MI"] == {"EUR": 1.0}


def test_a_hedge_wins_over_the_focus_and_the_holdings(
    mapped: tuple[dict[str, dict[str, float]], Diagnostics],
) -> None:
    out, _diag = mapped
    assert out["AGGH.MI"] == {"EUR": 1.0}
    assert out["IUSE.MI"] == {"EUR": 1.0}  # its holdings are all American


def test_a_configured_exposure_always_wins(
    mapped: tuple[dict[str, dict[str, float]], Diagnostics],
) -> None:
    out, diag = mapped
    assert out["LEFT.MI"] == {"JPY": 1.0}
    assert not [d for d in diag if d.context.get("ticker") == "LEFT.MI"]


def _notes(diag: Diagnostics) -> list[Diagnostic]:
    return [
        d for d in diag if d.code.startswith("currency_") and d.code != "currency_from_holdings"
    ]


@pytest.mark.parametrize("language", ["en", "it"])
def test_the_deduced_currency_is_said_in_the_report_language(
    mapped: tuple[dict[str, dict[str, float]], Diagnostics], language: str
) -> None:
    _out, diag = mapped
    t = Translator(language)
    texts = {d.context["ticker"]: t.diagnostic(d) for d in _notes(diag)}
    assert set(texts) == {"SGLN.MI", "IBTM.MI", "AGGH.MI", "IUSE.MI", "XEON.MI"}
    for d in _notes(diag):
        # a template filled in, not the English message as a fallback
        assert texts[d.context["ticker"]] != d.message or language == "en"
    if language == "it":
        assert "dollari" in texts["SGLN.MI"] and "coperto in EUR" in texts["IUSE.MI"]
        assert "investe in USD (Bonds, USD, Government)" in texts["IBTM.MI"]
    else:
        assert "priced in dollars" in texts["SGLN.MI"] and "hedged to EUR" in texts["IUSE.MI"]


def test_the_currency_section_of_the_report_shows_it(
    mapped: tuple[dict[str, dict[str, float]], Diagnostics],
) -> None:
    from types import SimpleNamespace

    from portfolio_xray.report.model import Callout
    from portfolio_xray.report.sections import currency

    _out, diag = mapped
    analysis = SimpleNamespace(
        currency_exposure={"USD": 600.0, "EUR": 400.0},
        total_value=1000.0,
        currency_metrics={"usd_pct": 0.6, "eur_pct": 0.4},
        diagnostics=diag,
        as_of=date(2026, 12, 25),
    )
    section = currency(analysis, AppConfig(), Translator("it"))  # type: ignore[arg-type]
    callouts = [b.text for b in section.blocks if isinstance(b, Callout)]
    assert any("SGLN.MI" in c and "dollari" in c for c in callouts)


# ------------------------------------------------- hedge names, variants
@pytest.mark.parametrize(
    "name",
    [
        "WisdomTree Physical Gold - EUR Daily Hedged",
        "Amundi MSCI World UCITS ETF EUR (Hedged)",
        "Xtrackers S&P 500 Swap UCITS ETF EUR-H",
        "Some Fund EUR Monthly Hedged Acc",
        "Some Fund EUR Hedged",
    ],
)
def test_hedge_variants_are_recognised(name: str) -> None:
    assert fund_currency((name,), None, None) == FundCurrency("EUR", "hedged")


@pytest.mark.parametrize(
    "name",
    [
        "iShares MSCI World EUR Unhedged",
        "Fund EUR Non-Hedged",
        "Fund non hedged EUR",
        "Fund unhedged to EUR",
        "Fund Not Hedged EUR",
        "iShares EUR High Yield Corp Bond UCITS ETF",
        "Xtrackers EUR-HY Corporate",
        "Fund EUR Hedge Fund Index",
    ],
)
def test_names_that_are_not_hedges(name: str) -> None:
    # neither a bond focus nor a commodity: only a hedge could give a currency
    assert fund_currency((name,), None, None) is None


def test_the_official_name_tells_a_hedge_the_broker_name_hides() -> None:
    # the broker abbreviates the name; the fund facts carry the official one
    gold = "JE00B8DFY052"
    names = {gold: "WT PHYS GOLD EUR"}
    config = AppConfig(
        instruments={
            gold: InstrumentConfig(
                ticker="GBSE.MI",
                label="WT PHYS GOLD EUR",
                name="WisdomTree Physical Gold - EUR Daily Hedged",
                asset_class="commodity",
                focus="Commodities, Precious Metals, Gold",
            )
        }
    )
    diag = Diagnostics()
    out = _currency_map(config, ["GBSE.MI"], {"GBSE.MI": gold}, [], diag, names)
    assert out["GBSE.MI"] == {"EUR": 1.0}
    assert diag.has("currency_from_hedge")


def test_a_manual_exposure_wins_over_a_hedge_variant() -> None:
    gold = "JE00B8DFY052"
    config = AppConfig(
        instruments={
            gold: InstrumentConfig(
                ticker="GBSE.MI",
                name="WisdomTree Physical Gold - EUR Daily Hedged",
                asset_class="commodity",
                currency_exposure={"USD": 1.0},
            )
        }
    )
    diag = Diagnostics()
    out = _currency_map(config, ["GBSE.MI"], {"GBSE.MI": gold}, [], diag, {})
    assert out["GBSE.MI"] == {"USD": 1.0}
    assert not diag.has("currency_from_hedge")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("UBS Core MSCI World UCITS ETF hEUR acc", "EUR"),
        ("UBS Core MSCI World hEUR", "EUR"),
        ("UBS ETF (IE) S&P 500 ESG UCITS ETF (hUSD) A-acc", "USD"),
        ("UBS MSCI EMU hGBP dis", "GBP"),
        ("UBS SBI Foreign AAA-BBB hCHF", "CHF"),
        ("Fund USD Hedged to EUR", "EUR"),
        ("Fund USD hedged to EUR Acc", "EUR"),
    ],
)
def test_ubs_share_classes_and_hedged_to(name: str, expected: str) -> None:
    assert fund_currency((name,), None, None) == FundCurrency(expected, "hedged")


@pytest.mark.parametrize("name", ["Fund HEUR Index", "Theurgy Capital", "Fund heuristic EUR"])
def test_a_lowercase_h_must_stand_alone_before_the_code(name: str) -> None:
    assert fund_currency((name,), None, None) is None
