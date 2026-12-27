"""Black-Litterman views resolved against the held funds."""

from __future__ import annotations

from portfolio_xray.config.models import AppConfig, InstrumentConfig, ViewConfig
from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.pipeline import _resolve_views

_INSTRUMENTS = {
    "IE00B4L5Y983": InstrumentConfig(ticker="EUNL.DE"),
    "IE00BYZK4552": InstrumentConfig(ticker="QDVE.DE"),
}
_TICKERS = {"IE00B4L5Y983": "EUNL.DE", "IE00BYZK4552": "QDVE.DE"}


def _resolve(*views: ViewConfig) -> tuple[list[tuple[str, ...]], Diagnostics]:
    diagnostics = Diagnostics()
    config = AppConfig(instruments=_INSTRUMENTS, views=list(views))
    return [v.assets for v in _resolve_views(config, _TICKERS, diagnostics)], diagnostics


def test_a_relative_view_between_two_funds_is_kept() -> None:
    assets, diagnostics = _resolve(
        ViewConfig(asset="QDVE.DE", benchmark="EUNL.DE", expected_return=0.02)
    )
    assert assets == [("QDVE.DE", "EUNL.DE")]
    assert not list(diagnostics)


def test_a_view_against_the_same_fund_under_another_name_is_dropped() -> None:
    assets, diagnostics = _resolve(
        ViewConfig(asset="EUNL.DE", benchmark="IE00B4L5Y983", expected_return=0.02),
        ViewConfig(asset="QDVE.DE", expected_return=0.08),
    )
    assert assets == [("QDVE.DE",)]
    assert [d.code for d in diagnostics] == ["bl_view_same_benchmark"]


def test_a_view_on_a_fund_no_longer_held_is_dropped_with_a_warning() -> None:
    config = AppConfig(
        instruments={**_INSTRUMENTS, "IE00BKM4GZ66": InstrumentConfig()},  # no ticker
        views=[
            ViewConfig(asset="EUNL.DE", expected_return=0.08),
            ViewConfig(asset="QDVE.DE", expected_return=0.08),
            ViewConfig(asset="EUNL.DE", benchmark="IE00BKM4GZ66", expected_return=0.02),
        ],
    )
    diagnostics = Diagnostics()
    held = {"IE00B4L5Y983": "EUNL.DE"}
    assert [v.assets for v in _resolve_views(config, held, diagnostics)] == [("EUNL.DE",)]
    assert diagnostics.codes() == ["bl_view_not_held"] * 2
    assert [d.context["asset"] for d in diagnostics] == ["QDVE.DE", "IE00BKM4GZ66"]
