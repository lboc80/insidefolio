"""The average cost of a line is in the currency of the line: it is converted
before it stands for a value in euro or is compared with one."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from insidefolio.config.draft import left_out
from insidefolio.portfolio.schema import Portfolio, Position
from insidefolio.portfolio.tax import position_gains
from insidefolio.report.build import build_document
from insidefolio.report.i18n import Translator
from tests import quick

RATE = 1.25  # dollars per euro
USD = {"EURUSD=X": pd.Series(RATE, index=quick.walk(1).index)}
BOND = "US912828YK08"
OTHER = quick.line(quick.FUND, 6000.0, 60, 90.0)


def _bond(**extra: Any) -> dict[str, Any]:
    terms = {"isin": BOND, "name": "T-NOTE", "kind": "fixed_coupon", "nominal": 10_000}
    return {**terms, "maturity": "2030-06-30", "coupon_pct": 3.0, **extra}


@pytest.mark.parametrize("told", [{"currency": "USD"}, {}])
def test_a_dollar_bond_at_cost_is_worth_euro_and_keeps_its_yield(
    told: dict[str, str], tmp_path: Path
) -> None:
    def run(currency: str, bond: dict[str, Any]) -> Any:
        path = quick.write(tmp_path, OTHER, quick.line(BOND, None, 10_000, 98.0, currency=currency))
        cfg = quick.config(tmp_path, bonds=[bond])
        return quick.analyse(path, cfg, quick.yahoo({**quick.series(), **USD}))

    euro, dollar = run("EUR", _bond()), run("USD", _bond(**told))
    assert euro.bond_values[BOND] == pytest.approx(9800.0)
    assert dollar.bond_values[BOND] == pytest.approx(9800.0 / RATE)
    assert dollar.bonds[0].ytm == pytest.approx(euro.bonds[0].ytm, abs=1e-5)
    assert dollar.bonds[0].modified_duration == pytest.approx(euro.bonds[0].modified_duration)


def test_a_fund_with_no_price_is_valued_at_its_converted_cost(tmp_path: Path) -> None:
    prices = {**quick.series(), **USD, "PROXY.DE": quick.walk(9)}
    del prices[quick.STOCK_TICKER]
    cfg = quick.config(tmp_path)
    young = cfg.instruments[quick.STOCK].model_copy(update={"proxy": "PROXY.DE"})
    cfg = cfg.model_copy(update={"instruments": {**cfg.instruments, quick.STOCK: young}})
    path = quick.write(tmp_path, OTHER, quick.line(quick.STOCK, None, 10, 180.0, currency="USD"))
    result = quick.analyse(path, cfg, quick.yahoo(prices))
    assert result.values[quick.STOCK_TICKER] == pytest.approx(1800.0 / RATE)


def test_without_a_rate_the_line_is_left_out_not_counted_as_euro(tmp_path: Path) -> None:
    path = quick.write(tmp_path, OTHER, quick.line(BOND, None, 10_000, 98.0, currency="USD"))
    cfg = quick.config(tmp_path, bonds=[_bond()])
    result = quick.analyse(path, cfg, quick.yahoo(quick.series()))
    assert result.total_value == pytest.approx(6000.0) and not result.bonds
    [note] = left_out(result.diagnostics)
    assert note.code == "position_without_value"
    for language, word in (("en", "left out"), ("it", "esclusa")):
        t = Translator(language)
        assert word in t.diagnostic(note)
        document = build_document(result, cfg, t)
        assert t.diagnostic(note) in [getattr(b, "text", "") for b in document.sections[0].blocks]


def test_a_portfolio_with_no_value_in_euro_says_what_is_missing(tmp_path: Path) -> None:
    path = quick.write(tmp_path, quick.line(BOND, None, 10_000, 98.0, currency="USD"))
    with pytest.raises(ValueError, match=rf"market_value.*{BOND}, USD"):
        quick.analyse(path, quick.config(tmp_path, bonds=[_bond()]), quick.yahoo(quick.series()))


def test_a_dollar_bond_without_a_rate_keeps_its_value_not_a_wrong_yield(tmp_path: Path) -> None:
    # 8,000 euro against 10,000 dollars of nominal: no yield can be read from that
    path = quick.write(tmp_path, OTHER, quick.line(BOND, 8000.0, 10_000, 98.0, currency="USD"))
    cfg = quick.config(tmp_path, bonds=[_bond(currency="USD")])
    result = quick.analyse(path, cfg, quick.yahoo(quick.series()))
    [bond] = result.bonds
    assert bond.market_value == pytest.approx(8000.0) and bond.ytm is None
    [note] = [d for d in result.diagnostics if d.code == "bond_ytm_unavailable"]
    assert note.context["isin"] == BOND


# ---------------------------------------------------------------------- tax
def _held(currency: str) -> Portfolio:
    share = Position(
        isin=quick.STOCK, name="X", quantity=10, value=1740.0, average_cost=180.0, currency=currency
    )
    return Portfolio(positions=(share,), total_value=1740.0)


def test_the_gain_compares_euro_with_euro() -> None:
    gains = position_gains(_held("USD"), {"X": quick.STOCK}, {"USD": 1 / 1.15})
    assert gains["X"] == pytest.approx((1740 - 1800 / 1.15) / 1740)
    assert position_gains(_held("USD"), {"X": quick.STOCK}, {"USD": None}) == {"X": 0.0}
    assert position_gains(_held("EUR"), {"X": quick.STOCK}, {"EUR": 1.0}) == {"X": 0.0}  # a loss


@pytest.mark.parametrize("rate", [True, False])
def test_the_tax_of_a_dollar_line(rate: bool, tmp_path: Path) -> None:
    line = quick.line(quick.STOCK, 1740.0, 17.4, 100.0, currency="USD")
    prices = {**quick.series(), **(USD if rate else {})}
    result = quick.analyse(
        quick.write(tmp_path, OTHER, line), quick.config(tmp_path), quick.yahoo(prices)
    )
    assert result.mean_variance_net_of_tax is not None
    gain = result.mean_variance_net_of_tax.gain_per_euro[quick.STOCK_TICKER]
    assert gain == pytest.approx(1 - 1 / RATE if rate else 0.0)
    assert result.diagnostics.has("cost_not_converted") is not rate
