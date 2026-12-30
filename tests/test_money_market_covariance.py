"""A money-market fund keeps its own variance: the Ledoit-Wolf shrinkage would
pull it towards the average variance of the equity funds next to it."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from insidefolio.config import AppConfig
from insidefolio.models.covariance import ledoit_wolf
from insidefolio.pipeline import _unshrunk, run_analysis
from insidefolio.risk.decomposition import decompose
from insidefolio.testing.fakes import activate
from insidefolio.testing.scenario import reference_scenario
from tests.test_pipeline import with_holdings_dir

FUNDS = ["WORLD", "CASH", "HEALTH", "UTILITIES"]  # the cash fund is not the last one
WEEKS = 52


@pytest.fixture(scope="module")
def prices() -> pd.DataFrame:
    """Ten years of weekly prices: three equity funds that move together, one flat fund."""
    rng = np.random.default_rng(1)
    n = 10 * WEEKS
    market = rng.normal(0.0015, 0.018, n)
    returns = {
        "WORLD": market + rng.normal(0, 0.004, n),
        "CASH": rng.normal(0.0003, 0.0004, n),
        "HEALTH": 0.8 * market + rng.normal(0, 0.012, n),
        "UTILITIES": 0.7 * market + rng.normal(0, 0.015, n),
    }
    index = pd.date_range("2015-01-02", periods=n + 1, freq="W-FRI")
    paths = {t: 100 * np.concatenate([[1.0], np.cumprod(1 + r)]) for t, r in returns.items()}
    return pd.DataFrame(paths, index=index)[FUNDS]


def vol(cov: pd.DataFrame, ticker: str) -> float:
    return float(np.sqrt(cov.loc[ticker, ticker]))


def test_the_money_market_fund_keeps_its_sample_volatility(prices: pd.DataFrame) -> None:
    measured = float(prices["CASH"].pct_change().std(ddof=0) * np.sqrt(WEEKS))
    assert measured == pytest.approx(0.003, abs=0.0005)
    assert vol(ledoit_wolf(prices, WEEKS), "CASH") > 3 * measured  # what the shrinkage does
    assert vol(ledoit_wolf(prices, WEEKS, ["CASH"]), "CASH") == pytest.approx(measured)


def test_the_other_funds_are_shrunk_as_if_it_were_not_there(prices: pd.DataFrame) -> None:
    others = [t for t in FUNDS if t != "CASH"]
    cov = ledoit_wolf(prices, WEEKS, {"CASH"})
    alone = ledoit_wolf(prices[others], WEEKS)
    pd.testing.assert_frame_equal(cov.loc[others, others], alone)


def test_the_matrix_stays_a_covariance(prices: pd.DataFrame) -> None:
    cov = ledoit_wolf(prices, WEEKS, ["CASH"])
    assert list(cov.index) == list(cov.columns) == FUNDS
    np.testing.assert_allclose(cov.to_numpy(), cov.to_numpy().T)
    assert np.linalg.eigvalsh(cov.to_numpy()).min() > 0


@pytest.mark.parametrize("unshrunk", [(), ("NOT HELD",), FUNDS])
def test_with_nothing_to_tell_apart_it_is_plain_ledoit_wolf(
    prices: pd.DataFrame, unshrunk: Iterable[str]
) -> None:
    pd.testing.assert_frame_equal(
        ledoit_wolf(prices, WEEKS, list(unshrunk)), ledoit_wolf(prices, WEEKS)
    )


def test_a_single_fund_next_to_the_money_market(prices: pd.DataFrame) -> None:
    pair = prices[["WORLD", "CASH"]]
    cov = ledoit_wolf(pair, WEEKS, ["CASH"])
    sample = pair.pct_change().dropna().cov(ddof=0) * WEEKS
    pd.testing.assert_frame_equal(cov, sample)


def test_it_adds_almost_no_risk_to_the_portfolio(prices: pd.DataFrame) -> None:
    values = {"WORLD": 30.0, "CASH": 50.0, "HEALTH": 10.0, "UTILITIES": 10.0}

    def share(cov: pd.DataFrame) -> float:
        table, *_ = decompose(cov, values)
        return float(table.set_index("Ticker").loc["CASH", "Risk_share"])

    assert share(ledoit_wolf(prices, WEEKS)) > 0.005
    assert abs(share(ledoit_wolf(prices, WEEKS, ["CASH"]))) < 0.005


def test_the_option_brings_the_old_method_back(example_config: AppConfig) -> None:
    model = example_config.model.model_copy(update={"money_market_shrinkage": True})
    before = example_config.model_copy(update={"model": model})
    assert _unshrunk(example_config, ["XEON.DE"]) == {"XEON.DE"}
    assert _unshrunk(before, ["XEON.DE"]) == frozenset()


def test_every_model_of_the_pipeline_uses_it(
    example_config: AppConfig, examples_dir: Path, tmp_path: Path
) -> None:
    """Risk, frontier, Black-Litterman and both mean-variance runs."""
    scenario = reference_scenario()
    config = with_holdings_dir(example_config, tmp_path)
    with activate(scenario.yahoo, scenario.http):
        a = run_analysis(config, examples_dir / "example_portfolio.csv", as_of=scenario.as_of)
    cash = "XEON.DE"
    risk = a.risk_decomposition.set_index("Ticker")
    assert float(risk.loc[cash, "Standalone_vol"]) < 0.01
    assert abs(float(risk.loc[cash, "Risk_share"])) < 0.005
    cov = a.frontier.cov
    assert vol(cov, cash) < 0.01
    assert vol(a.black_litterman.cov_bl, cash) < 0.01
    net = a.mean_variance_net_of_tax
    assert net is not None
    for result in (a.mean_variance, net.result):
        w = np.array([result.weights[t] for t in cov.columns])
        # the weights are rounded to five decimals
        expected = float(np.sqrt(w @ cov.to_numpy() @ w))
        assert result.expected_vol == pytest.approx(expected, rel=1e-4)
