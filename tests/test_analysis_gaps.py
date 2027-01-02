"""What one position lacks must not take the rest of the report with it, nor
pass unsaid: months for the simulations, weeks for the betas, keys of a shock."""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from rich.console import Console

from insidefolio.cli import _render, _to_jsonable
from insidefolio.config.models import AppConfig
from insidefolio.pipeline import PortfolioAnalysis
from insidefolio.report.build import build_document
from insidefolio.report.i18n import Translator
from insidefolio.report.metrics import from_analysis
from insidefolio.testing.fakes import FakeYahoo
from tests import quick

FUND_LINE = quick.line(quick.FUND, 6000.0, 60, 90.0)
STOCK_LINE = quick.line(quick.STOCK, 4000.0, 40, 90.0)


def _texts(result: PortfolioAnalysis, cfg: AppConfig, language: str, section: str) -> str:
    document = build_document(result, cfg, Translator(language))
    [found] = [s for s in document.sections if s.key == section]
    return " ".join(str(getattr(b, "text", "")) for b in found.blocks)


# ------------------------------------------------------------ only bonds
def test_a_portfolio_of_bonds_only_says_what_it_needs(tmp_path: Path) -> None:
    isin = "IT0005547408"
    bond = {"isin": isin, "name": "BTP", "kind": "fixed_coupon", "nominal": 8000}
    cfg = quick.config(tmp_path, bonds=[{**bond, "maturity": "2027-06-13", "coupon_pct": 3.25}])
    path = quick.write(tmp_path, quick.line(isin, 8108.0, 8000, 100.0))
    with pytest.raises(ValueError, match="no fund or single stock"):
        quick.analyse(path, cfg, quick.yahoo(quick.series()))


# ------------------------------------------------------------ Monte Carlo
class _NoMonths(FakeYahoo):
    """Yahoo refusing every monthly request."""

    def download(
        self, tickers: str, period: str | None = "max", interval: str = "1d", **_: Any
    ) -> pd.DataFrame:
        if interval == "1mo":
            self.errors[tickers] = "Too Many Requests. Rate limited. Try after a while."
            return pd.DataFrame()
        return super().download(tickers, period, interval)


def test_a_failed_monthly_request_falls_back_on_the_daily_prices(tmp_path: Path) -> None:
    path, cfg = quick.write(tmp_path, FUND_LINE, STOCK_LINE), quick.config(tmp_path)
    good = quick.yahoo(quick.series())
    bad = _NoMonths(good.market, extra=good.extra, currencies=good.currencies)
    today = date.today()  # an analysis of today asks Yahoo for its monthly bars
    expected, got = (quick.analyse(path, cfg, y, today).monte_carlo for y in (good, bad))
    assert expected is not None and got is not None
    for ticker, estimate in expected.parameters.per_asset.items():
        assert got.parameters.per_asset[ticker] == pytest.approx(estimate)
    assert got.summaries["gbm"].percentiles == pytest.approx(expected.summaries["gbm"].percentiles)


@pytest.mark.parametrize(
    ("listed", "runs"), [("2025-05-01", False), ("2025-04-01", True), ("2025-03-03", True)]
)
def test_new_listings_lose_the_simulations_not_the_report(
    listed: str, runs: bool, tmp_path: Path
) -> None:
    # complete months at the end of the 13 June analysis: May; April-May; March-May
    as_of = date(2025, 6, 13)
    prices = quick.series() | {quick.STOCK_TICKER: quick.walk(2, listed)}
    cfg = quick.config(tmp_path)
    result = quick.analyse(
        quick.write(tmp_path, STOCK_LINE, extracted=as_of), cfg, quick.yahoo(prices)
    )
    assert (result.monte_carlo is not None) is runs
    assert result.diagnostics.has("monte_carlo_skipped") is not runs
    text = _texts(result, cfg, "it", "monte-carlo")
    assert ("due mesi completi" in text) is not runs
    # no long market index here, and too few months of its own
    assert text.count("Block bootstrap non eseguito") == int(runs)
    assert result.diagnostics.has("mc_bootstrap_skipped") is runs
    assert not result.diagnostics.has("mc_bootstrap_portfolio_history")
    exported = _to_jsonable(result)["monte_carlo"]
    assert bool(exported) is runs
    _render(Console(quiet=True), result)


# ---------------------------------------------------------------- factors
def test_a_position_with_no_beta_is_named_in_the_report(tmp_path: Path) -> None:
    prices = quick.series() | {quick.STOCK_TICKER: quick.walk(2, "2024-11-01")}
    cfg = quick.config(tmp_path)
    path = quick.write(tmp_path, FUND_LINE, STOCK_LINE)
    result = quick.analyse(path, cfg, quick.yahoo(prices))
    [note] = [d for d in result.diagnostics if d.code == "factor_beta_excluded"]
    assert note.context["excluded"] == [quick.STOCK_TICKER]
    assert note.context["factors"] == ["Value", "Size"]  # one note, not one per factor
    assert note.context["share"] == "40.0%"
    for language in ("en", "it"):
        text = _texts(result, cfg, language, "factors")
        assert f"{quick.STOCK_TICKER} (40.0%" in text and "Value, Size" in text


# ----------------------------------------------------------------- stress
def test_an_extra_shock_applies_however_its_position_is_named(tmp_path: Path) -> None:
    keys = (quick.STOCK_TICKER, quick.STOCK, "ENI", "eni")
    scenarios = [{"name": k, "market_shock": 0.0, "extra": {k: -0.10}} for k in keys]
    stress = {"market_proxy": "MKT.DE", "historical": [], "parametric": scenarios}
    cfg = quick.config(tmp_path, model={"stress": stress})
    path = quick.write(tmp_path, FUND_LINE, STOCK_LINE)
    result = quick.analyse(path, cfg, quick.yahoo(quick.series()))
    losses = {r.name: r.loss_amount for r in result.stress.parametric}
    assert losses == pytest.approx(dict.fromkeys(keys, -400.0))


# ------------------------------------------------------------------- JSON
def test_the_json_has_the_figures_of_the_whole_portfolio_too(tmp_path: Path) -> None:
    isin = "IT0005547408"
    bond = {"isin": isin, "name": "BTP", "kind": "fixed_coupon", "nominal": 10_000}
    cfg = quick.config(tmp_path, bonds=[{**bond, "maturity": "2027-06-13", "coupon_pct": 3.25}])
    path = quick.write(tmp_path, FUND_LINE, STOCK_LINE, quick.line(isin, 10_000.0, 10_000, 100.0))
    result = quick.analyse(path, cfg, quick.yahoo(quick.series()))
    body: Any = _to_jsonable(result)
    for key, blend in (
        ("mean_variance", result.mean_variance_blend),
        ("black_litterman", result.black_litterman_blend),
    ):
        whole = body[key]["with_fixed_income"]
        assert whole["expected_vol"] == blend.expected_vol
        assert whole["expected_return"] == blend.expected_return
        assert whole["sharpe"] == blend.sharpe
        assert whole["expected_vol"] < 0.7 * body[key]["expected_vol"]  # half is bonds


# ------------------------------------------------ simulations and their months
def test_positions_with_no_common_month_are_not_simulated(tmp_path: Path) -> None:
    prices = quick.series() | {
        quick.FUND_TICKER: quick.walk(1, "2014-01-02", date(2021, 2, 26)),
        quick.STOCK_TICKER: quick.walk(2, "2021-01-04"),
    }
    cfg = quick.config(tmp_path)
    path = quick.write(tmp_path, FUND_LINE, STOCK_LINE)
    result = quick.analyse(path, cfg, quick.yahoo(prices))
    assert result.monte_carlo is None and result.diagnostics.has("mc_no_common_months")
    text = _texts(result, cfg, "it", "monte-carlo")
    assert "mesi completi di prezzi in comune" in text and quick.STOCK_TICKER in text


@pytest.mark.parametrize("steps", [12, 52])
def test_without_a_market_index_the_bootstrap_needs_monthly_steps(
    steps: int, tmp_path: Path
) -> None:
    simulations = {"n_simulations": 50, "n_simulations_multivariate": 50, "steps_per_year": steps}
    cfg = quick.config(tmp_path, model={"monte_carlo": simulations})
    path = quick.write(tmp_path, FUND_LINE, STOCK_LINE)
    result = quick.analyse(path, cfg, quick.yahoo(quick.series()))
    assert result.monte_carlo is not None
    assert ("bootstrap" in result.monte_carlo.summaries) is (steps == 12)
    assert result.diagnostics.has("mc_bootstrap_not_monthly") is (steps == 52)
    assert ("con 52 passi" in _texts(result, cfg, "it", "monte-carlo")) is (steps == 52)


# --------------------------------------------------- a factor without history
def test_a_new_factor_index_does_not_spoil_the_stress_figures(tmp_path: Path) -> None:
    shock = {"ticker": "FAC.DE", "shock": -0.2}
    scenarios = [
        {"name": "market", "market_shock": -0.1},
        {"name": "sector", "market_shock": -0.1, "factor": shock},
    ]
    stress = {"market_proxy": "MKT.DE", "historical": [], "parametric": scenarios}
    cfg = quick.config(tmp_path, model={"stress": stress})
    prices = quick.series() | {"FAC.DE": quick.walk(9, "2025-06-23")}
    path = quick.write(tmp_path, FUND_LINE, STOCK_LINE)
    result = quick.analyse(path, cfg, quick.yahoo(prices))
    market, sector = result.stress.parametric
    assert sector.loss_pct == pytest.approx(market.loss_pct)
    mean = from_analysis(result, cfg).mean_pct
    assert mean is not None and math.isfinite(mean)
    assert "FAC.DE: meno di 52 settimane" in _texts(result, cfg, "it", "stress")
