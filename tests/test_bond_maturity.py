"""Bonds close to maturity: the yield to maturity is earned only until the
bond is repaid, then the risk-free rate; a yield that cannot be computed is a
warning, not a stopped report."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from portfolio_xray.config import AppConfig
from portfolio_xray.config.models import BondConfig
from portfolio_xray.pipeline import run_analysis
from portfolio_xray.report.i18n import Translator
from portfolio_xray.testing.fakes import activate
from portfolio_xray.testing.scenario import ReferenceScenario, reference_scenario

ISIN = "IT0005547408"
NOMINAL = 40_000.0
SETTLED = date(2025, 7, 2)  # the scenario's 2025-06-30, settled T+2


@pytest.fixture(scope="module")
def scenario() -> ReferenceScenario:
    return reference_scenario()


def _bond(maturity: date, **changes: Any) -> BondConfig:
    fields: dict[str, Any] = {
        "isin": ISIN,
        "name": "BTP NEAR MATURITY",
        "kind": "fixed_coupon",
        "nominal": NOMINAL,
        "maturity": maturity,
        "coupon_pct": 1.0,
        "coupon_freq": 2,
        "accrual_start": date(2023, 6, 13),
        "annual_vol": 0.02,
    }
    return BondConfig(**{**fields, **changes})


def _run(
    scenario: ReferenceScenario,
    example_config: AppConfig,
    examples_dir: Path,
    tmp_path: Path,
    bond: BondConfig,
    price: float,
    *,
    valued: bool = True,
) -> Any:
    """The example portfolio with its BTP replaced by ``bond`` at ``price``
    (percent of nominal); ``valued=False`` leaves the bond without a market
    value, as the web form does, so it is valued at its average cost."""
    value = NOMINAL * price / 100
    row = (
        f"{bond.name};M.100001;{ISIN};{price};0;{NOMINAL:.0f};{NOMINAL:.0f};{value};0;0;0;{price};;;EUR"
        if valued
        else f"{bond.name};M.100001;{ISIN};;;{NOMINAL:.0f};;;;;;{price};;;EUR"
    )
    lines = (examples_dir / "example_portfolio.csv").read_text().splitlines()
    lines = [row if line.startswith("BTP ") else line for line in lines]
    tmp_path.mkdir(parents=True, exist_ok=True)
    portfolio = tmp_path / "portfolio.csv"
    portfolio.write_text("\n".join(lines) + "\n")
    model = example_config.model
    model = model.model_copy(
        update={
            "lookthrough": model.lookthrough.model_copy(update={"holdings_dir": str(tmp_path)}),
            "monte_carlo": model.monte_carlo.model_copy(
                update={"n_simulations": 2000, "n_simulations_multivariate": 1000}
            ),
        }
    )
    config = example_config.model_copy(update={"bonds": [bond], "model": model})
    with activate(scenario.yahoo, scenario.http):
        return run_analysis(config, portfolio, as_of=scenario.as_of)


def _years(maturity: date) -> float:
    return (maturity - SETTLED).days / 365.25


def test_a_bond_bought_below_par_earns_its_yield_only_until_it_matures(
    scenario: ReferenceScenario,
    example_config: AppConfig,
    examples_dir: Path,
    tmp_path: Path,
) -> None:
    maturity = date(2025, 8, 30)  # about two months away
    cheap = _run(
        scenario, example_config, examples_dir, tmp_path / "a", _bond(maturity), price=95.0
    )
    fair = _run(scenario, example_config, examples_dir, tmp_path / "b", _bond(maturity), price=99.8)
    (bond,) = cheap.bonds
    assert bond.ytm is not None and bond.ytm > 0.3  # 95 to 100.5 in two months
    rf = example_config.model.risk_free_rate
    years = _years(maturity)
    one_year = (1 + bond.ytm) ** years * (1 + rf) ** (1 - years) - 1
    assert cheap.mean_variance_blend.fixed_income_return == pytest.approx(one_year, rel=1e-9)
    assert cheap.black_litterman_blend.fixed_income_return == pytest.approx(one_year, rel=1e-9)
    # Both bonds are repaid at the same 100.5 two months from now and earn the
    # risk-free rate after that: ten years on, the two portfolios are worth
    # about the same.
    for method in ("gbm", "bootstrap", "multivariate"):
        got = cheap.monte_carlo.summaries[method].percentiles[50]
        ref = fair.monte_carlo.summaries[method].percentiles[50]
        assert got == pytest.approx(ref, rel=2e-3), method


def test_a_bond_that_settles_after_its_maturity_earns_the_risk_free_rate(
    scenario: ReferenceScenario,
    example_config: AppConfig,
    examples_dir: Path,
    tmp_path: Path,
) -> None:
    analysis = _run(
        scenario, example_config, examples_dir, tmp_path, _bond(date(2025, 7, 1)), price=100.2
    )
    rf = example_config.model.risk_free_rate
    assert analysis.mean_variance_blend.fixed_income_return == pytest.approx(rf)


@pytest.mark.parametrize("valued", [True, False], ids=["market value", "valued at cost"])
def test_a_yield_that_cannot_be_computed_is_a_warning(
    scenario: ReferenceScenario,
    example_config: AppConfig,
    examples_dir: Path,
    tmp_path: Path,
    valued: bool,
) -> None:
    # 103 for a bond repaid at 100.5 a day after settlement: no yield above
    # -100% a year prices it.
    maturity = date(2025, 7, 3)
    analysis = _run(
        scenario,
        example_config,
        examples_dir,
        tmp_path,
        _bond(maturity),
        price=103.0,
        valued=valued,
    )
    (bond,) = analysis.bonds
    assert bond.ytm is None
    assert 0 <= bond.modified_duration <= _years(maturity)
    rf = example_config.model.risk_free_rate
    assert analysis.mean_variance_blend.fixed_income_return == pytest.approx(rf)
    (diag,) = [d for d in analysis.diagnostics if d.code == "bond_ytm_unavailable"]
    assert diag.severity == "warning" and diag.context["isin"] == ISIN
    for language in ("en", "it"):
        text = Translator(language).diagnostic(diag)
        assert ISIN in text and "BTP NEAR MATURITY" in text and "{" not in text


def test_a_bond_days_from_maturity_has_a_duration_of_days(
    scenario: ReferenceScenario,
    example_config: AppConfig,
    examples_dir: Path,
    tmp_path: Path,
) -> None:
    # The yield is computable but close to -100% a year: discounting at it
    # would give a duration of years for a bond repaid in three days.
    maturity = date(2025, 7, 5)
    bond_cfg = _bond(maturity, coupon_pct=3.5, final_premium_pct=0.8)
    analysis = _run(scenario, example_config, examples_dir, tmp_path, bond_cfg, price=103.0)
    (bond,) = analysis.bonds
    assert bond.ytm is not None and bond.ytm < -0.9
    assert 0 <= bond.modified_duration <= _years(maturity)


def test_rate_between_earns_the_yield_until_maturity_then_the_risk_free_rate() -> None:
    from portfolio_xray.fixed_income.horizon import rate_between

    rf = 0.03
    assert rate_between(0.10, 5.0, 0.0, 1.0, rf) == 0.10  # alive the whole year
    assert rate_between(0.10, 0.5, 1.0, 2.0, rf) == rf  # already repaid
    assert rate_between(None, 5.0, 0.0, 1.0, rf) == rf  # no yield
    assert rate_between(0.10, 5.0, 1.0, 1.0, rf) == rf  # empty stretch
    half = rate_between(0.10, 0.5, 0.0, 1.0, rf)
    assert half == pytest.approx((1.10**0.5 * 1.03**0.5) - 1, rel=1e-12)


def test_bonds_that_outlive_the_horizon_keep_the_value_weighted_yield() -> None:
    from portfolio_xray.pipeline import ReconciledBond, _fixed_income_rates

    def held(value: float, ytm: float | None, years: float) -> ReconciledBond:
        cfg = _bond(date(2040, 1, 1))
        return ReconciledBond(ISIN, cfg, value, ytm, 5.0, 0.02, years_to_maturity=years)

    rf = 0.035
    rates = _fixed_income_rates([held(3000.0, 0.04, 12.0), held(1000.0, 0.02, 15.0)], 10, 12, rf)
    assert rates.shape == (120,)
    np.testing.assert_allclose(rates, 0.75 * 0.04 + 0.25 * 0.02, rtol=1e-12)
    # one bond repaid after a year and a half: its share earns rf from then on
    mixed = _fixed_income_rates([held(3000.0, 0.04, 12.0), held(1000.0, 0.10, 1.5)], 10, 12, rf)
    np.testing.assert_allclose(mixed[:18], 0.75 * 0.04 + 0.25 * 0.10, rtol=1e-12)
    np.testing.assert_allclose(mixed[18:], 0.75 * 0.04 + 0.25 * rf, rtol=1e-12)
    assert not _fixed_income_rates([], 10, 12, rf).any()
