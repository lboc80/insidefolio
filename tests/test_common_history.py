"""The positions must share at least 30 days of prices in the panel the models
use: counted there, after conversion, extension, weekends and filled holidays."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from portfolio_xray.config import AppConfig
from portfolio_xray.pipeline import MIN_PRICES, PortfolioAnalysis, _check_overlap
from portfolio_xray.prices.panel import FILL_DAYS, model_panel
from portfolio_xray.testing.openfigi_fake import FakeOpenFigi, install
from portfolio_xray.testing.scenario import ReferenceScenario, reference_scenario
from portfolio_xray.testing.stocks import STOCKS, add_stocks, stock_listings
from tests.test_single_stocks import analyse, stock_line, write_portfolio

DAYS = pd.bdate_range("2023-01-02", "2025-06-30")


def _panel(**series: pd.DatetimeIndex) -> pd.DataFrame:
    return pd.DataFrame(
        {t: pd.Series(np.arange(1.0, len(i) + 1), index=i) for t, i in series.items()}
    )


# --------------------------------------------------------------------- the count
@pytest.mark.parametrize("days", [29, 30, 31])
@pytest.mark.parametrize("gap", [0, FILL_DAYS, FILL_DAYS + 7])
def test_the_days_counted_are_those_of_the_panel(days: int, gap: int) -> None:
    # B lacks ``gap`` days inside the window; those beyond the fill are lost
    young = DAYS[-(days + max(0, gap - FILL_DAYS)) :]
    panel = _panel(A=young, B=DAYS.difference(young[10 : 10 + gap]))
    assert len(model_panel(panel, years=10)) == days
    if days >= MIN_PRICES:
        _check_overlap(panel, 10)
        return
    with pytest.raises(ValueError, match="common history") as caught:
        _check_overlap(panel, 10)
    text = str(caught.value)
    assert f"{days} days" in text and f"{MIN_PRICES} are needed" in text
    assert ("B has no price on 7 days" in text) == (gap > FILL_DAYS)
    assert (f"A has prices only from {young[0].date()}" in text) == (gap <= FILL_DAYS)


def test_weekends_do_not_count() -> None:
    every_day = pd.date_range("2025-05-20", "2025-06-30")  # 42 days, 30 of them weekdays
    _check_overlap(_panel(A=every_day, B=every_day), 10)
    with pytest.raises(ValueError, match="29 days"):
        _check_overlap(_panel(A=every_day[1:], B=every_day), 10)


def test_positions_that_never_meet_are_named_with_their_dates() -> None:
    panel = _panel(A=DAYS[-100:], B=DAYS[:200])
    with pytest.raises(ValueError, match="common history") as caught:
        _check_overlap(panel, 10)
    text = str(caught.value)
    assert f"A has prices only from {DAYS[-100].date()}" in text
    assert f"B only until {DAYS[199].date()}" in text


def test_the_years_of_the_optimisations_are_the_ones_counted() -> None:
    # years in common, but almost none of them in the last one
    ended = DAYS[: -(len(DAYS[DAYS >= "2024-06-30"]) - 10)]
    panel = _panel(A=DAYS, B=ended)
    _check_overlap(panel, 10)
    with pytest.raises(ValueError, match="last 1 year") as caught:
        _check_overlap(panel, 1)
    assert f"B only until {ended[-1].date()}" in str(caught.value)


# ------------------------------------------------------------------ the whole run
@pytest.fixture
def scenario(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ReferenceScenario:
    monkeypatch.chdir(tmp_path)
    install(monkeypatch, FakeOpenFigi(stock_listings()))
    scenario = reference_scenario()
    add_stocks(scenario.yahoo)
    return scenario


def _run(scenario: ReferenceScenario, tmp_path: Path, **eni: Any) -> PortfolioAnalysis:
    lines = [stock_line(scenario, STOCKS[name], 2000.0) for name in ("eni", "bp")]
    entry = {"ticker": "ENI.MI", "security_type": "common_stock", "bounds": [0, 1], **eni}
    config = AppConfig.model_validate({"instruments": {STOCKS["eni"].isin: entry}})
    return analyse(scenario, write_portfolio(tmp_path / "held.json", lines), config)


def _young_eni_and_bp_with_a_gap(scenario: ReferenceScenario, days: int, gap: int) -> None:
    eni = scenario.yahoo.daily("ENI.MI").iloc[-days:]
    scenario.yahoo.extra["BP.L"] = scenario.yahoo.daily("BP.L").drop(eni.index[7 : 7 + gap])
    scenario.yahoo.extra["ENI.MI"] = eni


@pytest.mark.parametrize(("days", "gap"), [(30, 0), (30, FILL_DAYS), (37, 12), (31, 0)])
def test_enough_days_in_common_are_analysed(
    days: int, gap: int, scenario: ReferenceScenario, tmp_path: Path
) -> None:
    _young_eni_and_bp_with_a_gap(scenario, days, gap)
    result = _run(scenario, tmp_path)
    assert result.tickers == ["ENI.MI", "BP.L"]
    assert len(result.portfolio_value) == days - max(0, gap - FILL_DAYS)


@pytest.mark.parametrize(("days", "gap"), [(30, 12), (36, 12), (30, 6)])
def test_a_gap_that_leaves_too_few_stops_the_run(
    days: int, gap: int, scenario: ReferenceScenario, tmp_path: Path
) -> None:
    _young_eni_and_bp_with_a_gap(scenario, days, gap)
    with pytest.raises(ValueError, match="common history") as caught:
        _run(scenario, tmp_path)
    text = str(caught.value)
    assert f"{days - gap + FILL_DAYS} days" in text and "BP.L has no price" in text


def test_a_proxy_that_extends_the_history_makes_the_gap_harmless(
    scenario: ReferenceScenario, tmp_path: Path
) -> None:
    _young_eni_and_bp_with_a_gap(scenario, 30, 12)
    result = _run(scenario, tmp_path, proxy="AAPL")
    assert result.tickers == ["ENI.MI", "BP.L"]
    assert len(result.portfolio_value) > 1000


def test_a_history_of_weekends_is_too_short_for_the_position_alone(
    scenario: ReferenceScenario, tmp_path: Path
) -> None:
    # 35 prices, 25 on weekdays: left out and said, the rest is analysed
    days = pd.date_range(end=scenario.yahoo.daily("ENI.MI").index[-1], periods=35)
    prices = np.linspace(10.0, 14.0, len(days))
    scenario.yahoo.extra["ENI.MI"] = pd.Series(prices, index=days)
    result = _run(scenario, tmp_path)
    assert result.tickers == ["BP.L"]
    [note] = [d for d in result.diagnostics if d.code == "fund_without_prices"]
    assert note.context["ticker"] == "ENI.MI"
