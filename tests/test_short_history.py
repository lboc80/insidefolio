"""A position with a short history cuts the common window of the whole
portfolio: the run must say so, with the dates, and the report must say on how
many months its risk figures rest."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from portfolio_xray.config import AppConfig
from portfolio_xray.diagnostics import Diagnostic, Diagnostics
from portfolio_xray.pipeline import PortfolioAnalysis, _warn_short_histories
from portfolio_xray.portfolio.schema import Portfolio
from portfolio_xray.prices.panel import ShortHistory, history_starts, short_histories
from portfolio_xray.report.i18n import Translator
from portfolio_xray.testing.openfigi_fake import FakeOpenFigi, install
from portfolio_xray.testing.scenario import ReferenceScenario, reference_scenario
from portfolio_xray.testing.stocks import STOCKS, add_stocks, etfcompare_holdings, stock_listings
from tests.test_single_stocks import (
    EM,
    WORLD,
    _fund_listings,
    _markdown,
    analyse,
    line,
    stock_line,
    write_portfolio,
)

END = pd.Timestamp("2025-06-30")


def ts(text: str) -> pd.Timestamp:
    return pd.Timestamp(text)


# ------------------------------------------------------------------ pure rules
def test_the_start_of_each_series_is_its_first_price() -> None:
    index = pd.bdate_range("2020-01-01", "2020-01-10")
    panel = pd.DataFrame(
        {"A": np.arange(len(index), dtype=float), "B": [np.nan] * 3 + [1.0] * (len(index) - 3)},
        index=index,
    )
    assert history_starts(panel) == {"A": ts("2020-01-01"), "B": ts("2020-01-06")}


def test_a_young_stock_among_long_funds_is_flagged() -> None:
    starts = {"WORLD": ts("2009-09-25"), "EM": ts("2014-05-30"), "NEW": ts("2025-03-31")}
    assert short_histories(starts, END) == [
        ShortHistory("NEW", ts("2025-03-31"), ts("2014-05-30"), ())
    ]


def test_a_few_months_less_is_not_relevant() -> None:
    # the reference scenario: the two youngest funds start four months apart,
    # and the next one only four years before them
    starts = {
        "EUNL.DE": ts("2009-09-25"),
        "SXR8.DE": ts("2010-05-19"),
        "IS3N.DE": ts("2014-05-30"),
        "XMEU.DE": ts("2007-01-04"),
        "IUSN.DE": ts("2007-12-13"),
        "QDVE.DE": ts("2000-01-04"),
        "XEON.DE": ts("2007-06-26"),
        "IS3Q.DE": ts("2014-10-06"),
    }
    assert short_histories(starts, END) == []


def test_young_stocks_more_than_a_year_apart_are_two_steps() -> None:
    starts = {"WORLD": ts("2009-09-25"), "A": ts("2025-03-31"), "B": ts("2023-12-01")}
    assert short_histories(starts, END) == [
        ShortHistory("A", ts("2025-03-31"), ts("2023-12-01"), ()),
        ShortHistory("B", ts("2023-12-01"), ts("2009-09-25"), ("A",)),
    ]


def test_two_young_stocks_are_flagged_together() -> None:
    # without either one alone the window would gain a month: both cut it
    starts = {"WORLD": ts("2009-09-25"), "A": ts("2025-03-31"), "B": ts("2025-02-28")}
    assert short_histories(starts, END) == [
        ShortHistory("A", ts("2025-03-31"), ts("2009-09-25"), ("B",)),
        ShortHistory("B", ts("2025-02-28"), ts("2009-09-25"), ("A",)),
    ]


def test_each_step_of_a_staircase_is_flagged() -> None:
    starts = {"OLD": ts("2000-01-04"), "FUND": ts("2019-06-03"), "NEW": ts("2025-03-31")}
    assert short_histories(starts, END) == [
        ShortHistory("NEW", ts("2025-03-31"), ts("2019-06-03"), ()),
        ShortHistory("FUND", ts("2019-06-03"), ts("2000-01-04"), ("NEW",)),
    ]


def test_one_position_has_nothing_to_compare_with() -> None:
    assert short_histories({"ONLY": ts("2025-03-31")}, END) == []


# ------------------------------------------------------------------ the run
YOUNG = date(2025, 3, 31)


@pytest.fixture
def young_scenario() -> ReferenceScenario:
    scenario = reference_scenario()
    add_stocks(scenario.yahoo, ["apple"], start=YOUNG)
    etfcompare_holdings(scenario.http, WORLD, "world")
    etfcompare_holdings(scenario.http, EM, "em")
    return scenario


@pytest.fixture
def young_openfigi(
    example_config: AppConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> FakeOpenFigi:
    monkeypatch.chdir(tmp_path)
    fake = FakeOpenFigi({**_fund_listings(example_config), **stock_listings()})
    install(monkeypatch, fake)
    return fake


@pytest.fixture
def young(
    young_scenario: ReferenceScenario, young_openfigi: FakeOpenFigi, tmp_path: Path
) -> PortfolioAnalysis:
    positions = [
        line(WORLD, "ISHARES CORE MSCI WORLD UCITS ETF", 30000.0),
        line(EM, "ISHARES CORE MSCI EM IMI UCITS ETF", 8000.0),
        stock_line(young_scenario, STOCKS["apple"], 400.0),
    ]
    return analyse(young_scenario, write_portfolio(tmp_path / "young.json", positions))


def test_a_young_stock_with_a_small_weight_is_named_with_its_dates(
    young: PortfolioAnalysis,
) -> None:
    [cut] = [d for d in young.diagnostics if d.code == "history_cut_short"]
    assert cut.severity == "warning"
    assert cut.context["ticker"] == "AAPL"
    assert cut.context["name"]
    assert cut.context["weight"] == "1.0%"
    assert cut.context["start"] == YOUNG.isoformat()
    assert date.fromisoformat(str(cut.context["start_without"])).year < 2015
    # prices are neither invented nor dropped: the stock is in, the window is short
    assert "AAPL" in young.tickers
    assert young.full_history is not None and young.full_history.months < 4
    assert young.model_history is not None and young.model_history.months < 4
    assert young.full_history.start == YOUNG


def test_the_report_warns_in_the_risk_section_and_in_the_conclusions(
    young: PortfolioAnalysis, tmp_path: Path
) -> None:
    [cut] = [d for d in young.diagnostics if d.code == "history_cut_short"]
    warnings = {}
    for language, months in (("en", "3 months"), ("it", "3 mesi")):
        warnings[language] = warning = Translator(language).diagnostic(cut)
        assert "AAPL" in warning and "2025-03-31" in warning
        text = _markdown(young, tmp_path, language)
        risk, conclusions = (_section(text, language, key) for key in ("risk", "conclusions"))
        assert warning in risk and warning in conclusions
        assert months in conclusions
    assert warnings["it"] != warnings["en"]


def _section(markdown: str, language: str, key: str) -> str:
    """The text of one section of a Markdown report (``## N. Title`` to the next)."""
    title = str(Translator(language)(f"sections.{key}.title"))
    for part in markdown.split("\n## ")[1:]:
        if part.split("\n", 1)[0].split(". ", 1)[-1] == title:
            return part
    raise AssertionError(f"no section {title!r}")


def test_an_etf_only_portfolio_with_a_long_history_has_no_warning(
    young_scenario: ReferenceScenario, young_openfigi: FakeOpenFigi, tmp_path: Path
) -> None:
    positions = [
        line(WORLD, "ISHARES CORE MSCI WORLD UCITS ETF", 30000.0),
        line(EM, "ISHARES CORE MSCI EM IMI UCITS ETF", 8000.0),
    ]
    result = analyse(young_scenario, write_portfolio(tmp_path / "etf.json", positions))
    assert not result.diagnostics.has("history_cut_short")
    assert result.full_history is not None and result.full_history.months > 100


# ------------------------------------------------- what the messages say
def _cuts(starts: dict[str, str], end: str = "2025-06-30") -> list[Diagnostic]:
    """The warnings of a portfolio whose positions start on ``starts``."""
    days = pd.bdate_range(min(starts.values()), end)
    extended = pd.DataFrame(
        {t: pd.Series(1.0, index=days[days >= pd.Timestamp(s)]) for t, s in starts.items()},
        index=days,
    )
    diagnostics = Diagnostics()
    _warn_short_histories(
        extended,
        extended.dropna(),
        dict.fromkeys(starts, 100.0),
        100.0 * len(starts),
        {t: t for t in starts},
        Portfolio(positions=(), total_value=0.0, cash=0.0),
        10,
        diagnostics,
    )
    return list(diagnostics)


def test_each_step_gives_its_own_date_and_the_real_common_start() -> None:
    cuts = _cuts({"ETF": "2009-09-25", "B": "2023-12-01", "A": "2025-03-31"})
    a, b = cuts
    assert (a.code, b.code) == ("history_cut_short", "history_cut_short_together")
    en, it = Translator("en"), Translator("it")
    assert en.diagnostic(a) == (
        "A (A, 33.3% of the portfolio) has prices only from 2025-03-31. The common history of all"
        " positions starts on 2025-03-31: covariance, drawdown and rolling windows rest on 3"
        " months. Without it the history would start on 2023-12-01 (19 months). The optimisations"
        " use at most the last 10 years of it."
    )
    assert en.diagnostic(b) == (
        "B (B, 33.3% of the portfolio) has prices only from 2023-12-01. The common history of all"
        " positions starts on 2025-03-31: covariance, drawdown and rolling windows rest on 3"
        " months. Without it and without A the history would start on 2009-09-25 (189 months)."
        " The optimisations use at most the last 10 years of it."
    )
    assert it.diagnostic(b) == (
        "B (B, 33.3% del portafoglio) ha prezzi solo dal 2023-12-01. La storia comune di tutte le"
        " posizioni parte dal 2025-03-31: covarianza, drawdown e finestre mobili si basano su 3"
        " mesi. Senza di essa e senza A la storia partirebbe dal 2009-09-25 (189 mesi). Le"
        " ottimizzazioni ne usano al massimo gli ultimi 10 anni."
    )
    for cut in cuts:  # the untranslated message says the same
        assert en.diagnostic(cut) == cut.message


def test_positions_that_start_close_together_do_not_claim_the_common_start() -> None:
    cuts = _cuts({"ETF": "2009-09-25", "B": "2025-01-02", "A": "2025-03-31"})
    assert {c.context["ticker"]: c.context["start"] for c in cuts} == {
        "A": "2025-03-31",
        "B": "2025-01-02",
    }
    for cut in cuts:
        for language in ("en", "it"):
            text = Translator(language).diagnostic(cut)
            assert cut.context["common_start"] == "2025-03-31" and "2025-03-31" in text
            assert "no earlier" not in text and "non iniziano prima" not in text
