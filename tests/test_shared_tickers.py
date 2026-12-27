"""An entry left in the configuration after a sale can share its ticker with a
position held, as after a corporate action that changed the ISIN: a ticker
means the position held, an ISIN means itself, in whatever order they come."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from portfolio_xray.config import AppConfig
from portfolio_xray.config.models import InstrumentConfig, ViewConfig
from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.pipeline import PortfolioAnalysis, _resolve_views, _ticker_for_key
from portfolio_xray.report.i18n import Translator
from portfolio_xray.testing.openfigi_fake import FakeOpenFigi, install
from portfolio_xray.testing.scenario import ReferenceScenario, reference_scenario
from portfolio_xray.testing.stocks import STOCKS, add_stocks, stock_listings
from tests.test_single_stocks import _markdown, analyse, stock_line, write_portfolio

ENI, BP = STOCKS["eni"].isin, STOCKS["bp"].isin
OLD = "IT0000000015"
both_orders = pytest.mark.parametrize("old_first", [True, False], ids=["old first", "held first"])
Run = Callable[..., PortfolioAnalysis]


@pytest.fixture
def scenario(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ReferenceScenario:
    monkeypatch.chdir(tmp_path)
    install(monkeypatch, FakeOpenFigi(stock_listings()))
    scenario = reference_scenario()
    add_stocks(scenario.yahoo)
    return scenario


@pytest.fixture
def run(scenario: ReferenceScenario, tmp_path: Path) -> Run:
    """ENI and BP, half each, with the entry of a former ISIN of ENI."""

    def run(old_first: bool, old: dict[str, Any] | None = None, **extra: Any) -> PortfolioAnalysis:
        entries = [
            (OLD, {"ticker": "ENI.MI", "bounds": [0, 1], **(old or {})}),
            (ENI, {"ticker": "ENI.MI", "bounds": [0, 1], "security_type": "common_stock"}),
        ]
        config = AppConfig.model_validate(
            {"instruments": dict(entries if old_first else entries[::-1]), **extra}
        )
        lines = [stock_line(scenario, STOCKS[name], 2000.0) for name in ("eni", "bp")]
        return analyse(scenario, write_portfolio(tmp_path / "held.json", lines), config)

    return run


# ------------------------------------------------------------------ the whole run
@both_orders
@pytest.mark.parametrize("key", ["ENI.MI", "ENI", ENI])
def test_views_and_benchmark_find_the_position_held(run: Run, old_first: bool, key: str) -> None:
    result = run(
        old_first,
        views=[{"asset": key, "expected_return": 0.08}],
        model={"black_litterman": {"prior": "capm", "benchmark": key}},
        scenarios={
            "core": [key],
            "frontier": [{"name": "In", "sell": {"BP.L": 100}, "buy": {key: 1}}],
        },
    )
    assert len(result.black_litterman.view_diagnostics) == 1
    assert result.black_litterman.prior_weights["ENI.MI"] == pytest.approx(1.0)
    scenarios = {s.name: s for s in result.frontier.scenarios}
    assert scenarios["In"].metrics is not None and "Sell BP -> ENI" in scenarios
    assert not {"bl_view_not_held", "bl_benchmark_not_held"} & set(result.diagnostics.codes())


@both_orders
def test_the_isin_no_longer_held_is_not_the_position_with_its_ticker(
    run: Run, old_first: bool
) -> None:
    result = run(
        old_first,
        views=[{"asset": OLD, "expected_return": 0.08}],
        model={"black_litterman": {"prior": "capm", "benchmark": OLD}},
        scenarios={
            "core": [OLD],
            "frontier": [
                {"name": "Buy", "sell": {"BP.L": 100}, "buy": {OLD: 1}},
                {"name": "Sell", "sell": {OLD: 100}, "buy": {"BP.L": 1}},
            ],
        },
    )
    assert result.black_litterman.view_diagnostics == []
    assert result.black_litterman.prior_weights["ENI.MI"] == pytest.approx(0.5, abs=1e-3)
    assert result.diagnostics.has("bl_view_not_held")
    assert result.diagnostics.has("bl_benchmark_not_held")
    buy, sell = result.frontier.scenarios  # and none built on the core
    assert buy.metrics is None and "missing destination" in buy.info and OLD in buy.info
    assert sell.metrics is None and OLD in sell.info


@both_orders
def test_the_entry_no_longer_held_does_not_describe_the_position_held(
    run: Run, old_first: bool
) -> None:
    expected = run(old_first)
    for old in ({"cash_like": True}, {"asset_class": "bond"}):
        result = run(old_first, old)
        assert result.bounds == expected.bounds
        assert result.stress.betas == expected.stress.betas
        assert result.stress.betas["ENI.MI"] > 0.0
        assert result.lookthrough is not None
        assert set(result.lookthrough.rows["fund"]) == {"ENI.MI", "BP.L"}
        assert result.diagnostics.codes() == expected.diagnostics.codes()


@both_orders
def test_the_fallback_beta_is_that_of_the_position_held(
    run: Run, scenario: ReferenceScenario, old_first: bool
) -> None:
    scenario.yahoo.extra["ENI.MI"] = scenario.yahoo.daily("ENI.MI").iloc[-60:]  # too few weeks
    expected = run(old_first).stress.betas["ENI.MI"]
    assert run(old_first, {"beta_fallback": 3.0}).stress.betas["ENI.MI"] == expected != 3.0


def test_two_positions_held_with_one_ticker_are_a_clear_error(
    scenario: ReferenceScenario, tmp_path: Path
) -> None:
    eni, bp = (stock_line(scenario, STOCKS[name], 2000.0) for name in ("eni", "bp"))
    path = write_portfolio(tmp_path / "held.json", [eni, {**eni, "isin": OLD}, bp])
    config = AppConfig(instruments={OLD: InstrumentConfig(ticker="ENI.MI", bounds=(0.0, 1.0))})
    with pytest.raises(ValueError, match="same ticker") as caught:
        analyse(scenario, path, config)
    assert all(text in str(caught.value) for text in ("ENI.MI", ENI, OLD))


# --------------------------------------------------------------------- the rule
def _config(entries: dict[str, str | None], reverse: bool) -> AppConfig:
    items = list(entries.items())[:: -1 if reverse else 1]
    return AppConfig(instruments={i: InstrumentConfig(ticker=t) for i, t in items})


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("ENI.MI", "ENI.MI"),
        ("eni", "ENI.MI"),
        (ENI, "ENI.MI"),
        (OLD, None),
        ("BP.L", None),  # configured, not held
        ("BP", None),
        ("T", None),  # the full ticker of a share sold, not T.TO without its suffix
        ("T.TO", "T.TO"),
        ("GONE", None),
    ],
)
def test_what_a_key_means(key: str, expected: str | None, reverse: bool) -> None:
    att, telus = "US00206R1023", "CA87971M1032"
    config = _config({OLD: "ENI.MI", ENI: "ENI.MI", BP: "BP.L", att: "T", telus: "T.TO"}, reverse)
    diagnostics = Diagnostics()
    held = {ENI: "ENI.MI", telus: "T.TO"}
    assert _ticker_for_key(config, key, held, diagnostics) == expected
    assert diagnostics.codes() == []


@pytest.mark.parametrize("reverse", [False, True])
def test_a_key_that_could_mean_two_positions_is_not_guessed(reverse: bool) -> None:
    config = _config({ENI: "ENI.MI", OLD: "ENI.DE", BP: "BP.L"}, reverse)
    config = config.model_copy(
        update={
            "views": [
                ViewConfig(asset="ENI", expected_return=0.08),
                ViewConfig(asset="BP", benchmark="ENI", expected_return=0.02),
                ViewConfig(asset="ENI.DE", expected_return=0.05),
            ]
        }
    )
    diagnostics = Diagnostics()
    held = {ENI: "ENI.MI", OLD: "ENI.DE", BP: "BP.L"}
    assert [v.assets for v in _resolve_views(config, held, diagnostics)] == [("ENI.DE",)]
    [note] = diagnostics  # once, and not as a position that is not held
    assert note.code == "ticker_ambiguous"
    for language in ("en", "it"):
        assert "ENI.DE, ENI.MI" in Translator(language).diagnostic(note)
    assert Translator("en").diagnostic(note) == note.message
    # only one of the two is held: nothing to choose
    assert _ticker_for_key(config, "ENI", {OLD: "ENI.DE"}, Diagnostics()) == "ENI.DE"


def test_an_ambiguous_benchmark_is_said_in_the_report(
    scenario: ReferenceScenario, tmp_path: Path
) -> None:
    scenario.yahoo.extra["ENI.DE"] = scenario.yahoo.daily("BP.L")
    scenario.yahoo.currencies["ENI.DE"] = "EUR"
    eni, bp = (stock_line(scenario, STOCKS[name], 2000.0) for name in ("eni", "bp"))
    path = write_portfolio(tmp_path / "held.json", [eni, {**bp, "isin": OLD, "currency": "EUR"}])
    entry = {"security_type": "common_stock", "bounds": [0, 1]}
    config = AppConfig.model_validate(
        {
            "instruments": {OLD: {"ticker": "ENI.DE", **entry}},
            "model": {"black_litterman": {"prior": "capm", "benchmark": "ENI"}},
        }
    )
    result = analyse(scenario, path, config)
    assert result.black_litterman.prior_weights["ENI.MI"] < 0.9  # the current weights
    [note] = [d for d in result.diagnostics if d.code == "ticker_ambiguous"]
    assert not result.diagnostics.has("bl_benchmark_not_held")
    for language in ("en", "it"):
        assert Translator(language).diagnostic(note) in _markdown(result, tmp_path, language)


def test_a_scenario_with_an_ambiguous_key_is_skipped_whole(
    scenario: ReferenceScenario, tmp_path: Path
) -> None:
    # selling "all" of what is not held is ignored, but ENI is held: twice
    scenario.yahoo.extra["ENI.DE"] = scenario.yahoo.daily("ENI.MI")
    scenario.yahoo.currencies["ENI.DE"] = "EUR"
    eni, bp, apple = (stock_line(scenario, STOCKS[n], 2000.0) for n in ("eni", "bp", "apple"))
    path = write_portfolio(tmp_path / "held.json", [eni, {**eni, "isin": OLD}, bp, apple])
    entry = {"ticker": "ENI.DE", "security_type": "common_stock", "bounds": [0, 1]}
    sales = {
        "Ambiguous": {"ENI": "all", "BP.L": "all"},
        "Not held": {"GONE": "all", "BP.L": "all"},
    }
    config = AppConfig.model_validate(
        {
            "instruments": {OLD: entry},
            "scenarios": {
                "frontier": [{"name": n, "sell": s, "buy": {"AAPL": 1}} for n, s in sales.items()]
            },
        }
    )
    result = analyse(scenario, path, config)
    ambiguous, not_held = result.frontier.scenarios
    assert ambiguous.metrics is None and "ENI" in ambiguous.info
    assert not_held.metrics is not None
    assert result.diagnostics.codes().count("ticker_ambiguous") == 1
