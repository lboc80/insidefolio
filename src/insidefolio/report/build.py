"""Assemble the report: choose the sections, run them, wrap them in a document."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from insidefolio.config.draft import left_out
from insidefolio.config.models import AppConfig
from insidefolio.report import sections
from insidefolio.report.i18n import Translator, translator_for
from insidefolio.report.model import Callout, Document, Section

if TYPE_CHECKING:
    from insidefolio.pipeline import PortfolioAnalysis

__all__ = ["SECTIONS", "build_document", "select_sections"]

SectionBuilder = Callable[["PortfolioAnalysis", AppConfig, Translator], Section]

SECTIONS: dict[str, SectionBuilder] = {
    "black-litterman": sections.black_litterman,
    "monte-carlo": sections.monte_carlo,
    "stress": sections.stress,
    "risk": sections.risk,
    "currency": sections.currency,
    "factors": sections.factors,
    "concentration": sections.concentration,
    "frontier": sections.efficient_frontier,
    "conclusions": sections.conclusions,
}
"""Every section in report order; the position (from 1) is its number."""

CONCLUSIONS = "conclusions"

_VALUED_AT_COST = ("fund_valued_at_cost", "fund_valued_at_cost_fx")
_UP_FRONT = (
    *_VALUED_AT_COST,
    "cost_not_converted",
    "bounds_recomputed",
    "proxy_by_index",
    "proxy_by_focus",
    "security_type_unknown",
    "scale_jump_kept",
    "scale_errors_fixed",
    "ticker_ambiguous",
    "bl_view_not_held",
    "bl_benchmark_not_held",
)
"""Diagnostics said at the start of the report, after the lines left out."""


def select_sections(requested: Sequence[str] | None) -> list[str]:
    """The section keys to build, in report order.

    ``requested`` holds keys or 1-based numbers (``None`` or empty = all).
    The conclusions are always included: they read every metric, whatever
    sections are shown.
    """
    keys = list(SECTIONS)
    if not requested:
        return keys
    chosen: set[str] = {CONCLUSIONS}
    for item in requested:
        name = str(item).strip().lower()
        if name in SECTIONS:
            chosen.add(name)
        elif name.isdigit() and 1 <= int(name) <= len(keys):
            chosen.add(keys[int(name) - 1])
        else:
            raise ValueError(
                f"unknown section {item!r}; choose from {', '.join(keys)} or 1-{len(keys)}"
            )
    return [k for k in keys if k in chosen]


def _positions(analysis: PortfolioAnalysis, t: Translator) -> str:
    """How many funds, single stocks and bonds the analysis holds."""
    funds, bonds = len(analysis.funds), len(analysis.bond_values)
    if not analysis.stocks:
        return t("document.positions", funds=funds, bonds=bonds)
    return t(
        "document.positions_with_stocks", funds=funds, stocks=len(analysis.stocks), bonds=bonds
    )


def build_document(
    analysis: PortfolioAnalysis,
    config: AppConfig,
    translator: Translator | None = None,
) -> Document:
    """The report of ``analysis`` as a format-neutral document."""
    t = translator or translator_for(config.report)
    built = tuple(
        SECTIONS[key](analysis, config, t) for key in select_sections(config.report.sections)
    )
    facts: tuple[str, ...] = (
        t("document.as_of", date=analysis.as_of.strftime("%d/%m/%Y")),
        t("document.value", value=f"{analysis.total_value:,.2f}"),
        _positions(analysis, t),
    )
    value = analysis.left_out_value
    if value:
        share = value / (analysis.total_value + value)
        facts += (t("document.left_out", value=f"{value:,.0f}", share=f"{share:.1%}"),)
    # Said up front, in whichever section comes first.
    notes = left_out(analysis.diagnostics)
    out = {d.context["isin"] for d in notes}  # what a line left out is worth is said there
    notes += [
        d
        for d in analysis.diagnostics
        if d.code in _UP_FRONT and not (d.code in _VALUED_AT_COST and d.context["isin"] in out)
    ]
    if notes:
        callouts = tuple(Callout(t.diagnostic(d), "warning") for d in notes)
        built = (replace(built[0], blocks=callouts + built[0].blocks), *built[1:])
    return Document(
        title=config.report.title,
        subtitle=analysis.portfolio.label,
        as_of=analysis.as_of,
        language=t.language,
        disclaimer=t("disclaimer"),
        sections=built,
        facts=facts,
    )
