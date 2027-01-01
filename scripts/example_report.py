"""Regenerate the sample report linked from the README, and its page images.

    python scripts/example_report.py

Writes ``examples/example_report.pdf`` and the ``examples/report-*.png`` pages.
The portfolio is the bundled example; prices, exchange rates and fund holdings
come from the fakes the tests use, so nothing is real and nothing is downloaded:
any attempt to open a connection makes the script fail. It works in a temporary
folder and copies the results into ``examples/`` only if every step succeeded.

Needs the ``dev`` extra and ``pdftoppm`` (Poppler).
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any, NoReturn
from unittest import mock

import reportlab.rl_config
from pypdf import PdfReader

from insidefolio.config import load_config
from insidefolio.pipeline import run_analysis
from insidefolio.prices.http import THROTTLE
from insidefolio.report.build import build_document
from insidefolio.report.i18n import translator_for
from insidefolio.report.renderers.pdf import PdfRenderer
from insidefolio.testing.clock import no_sleep
from insidefolio.testing.fakes import FakeHttp, FakeYahoo, activate, ecb_route, justetf_routes
from insidefolio.testing.issuer_fakes import IssuerFakes
from insidefolio.testing.universe import AS_OF, FX_KEY, example_market

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
TITLE = "Example report (simulated data)"
PDF_NAME = "example_report.pdf"
DPI = 80

#: Image -> (text that identifies a page, pages to move on from it). A chart
#: page holds no text, so the frontier is found from the tables before it.
PAGES: dict[str, tuple[str, int]] = {
    "report-cover.png": (TITLE, 0),
    "report-allocation.png": ("Allocation: current vs optimised", 0),
    "report-risk.png": ("Contribution of each position to volatility", 0),
    "report-frontier.png": ("Weights at the optimal points", 1),
    "report-conclusions.png": ("Main indicators", 0),
}


def write_pdf(work: Path) -> Path:
    """Analyse a copy of the example in ``work`` on simulated data."""
    portfolio = Path(shutil.copy(EXAMPLES / "example_portfolio.csv", work))
    config = load_config(shutil.copy(EXAMPLES / "config.example.yaml", work)).config
    # never the cache in examples/, which may hold files downloaded by a real run
    lookthrough = config.model.lookthrough.model_copy(
        update={"holdings_dir": str(work / "holdings")}
    )
    config = config.model_copy(
        update={
            "report": config.report.model_copy(update={"title": TITLE}),
            "model": config.model.model_copy(update={"lookthrough": lookthrough}),
        }
    )

    market = example_market(AS_OF)
    fx = market.fx_series(FX_KEY, date(1999, 1, 4), 1.15, 0.08)
    yahoo = FakeYahoo(market, extra={FX_KEY: fx}, currencies={"IWDA.L": "USD"})
    http = FakeHttp()
    justetf_routes(http, market)
    ecb_route(http, fx)
    IssuerFakes(as_of=AS_OF.strftime("%d-%b-%Y")).register(http)

    attempts: list[Any] = []

    def refuse(_socket: socket.socket, address: Any) -> NoReturn:
        attempts.append(address)
        raise ConnectionRefusedError("the example report never uses the network")

    with (
        activate(yahoo, http),
        no_sleep(),
        mock.patch.object(THROTTLE, "min_interval", 0),
        mock.patch.object(socket.socket, "connect", refuse),
    ):
        analysis = run_analysis(config, portfolio, as_of=AS_OF)
    if attempts:  # the analysis may have turned the refusal into a warning
        sys.exit(f"the analysis tried to use the network: {attempts}")

    for diagnostic in analysis.diagnostics:
        if diagnostic.severity == "warning":
            print(f"warning in the report: {diagnostic.message}")

    translator = translator_for(config.report)
    path = work / PDF_NAME
    # no creation date or random id: the same code writes the same file
    with mock.patch.object(reportlab.rl_config, "invariant", 1):
        PdfRenderer(path, translator).render(build_document(analysis, config, translator))
    return path


def page_number(texts: list[str], marker: str, offset: int) -> int:
    """The 1-based number of the page ``offset`` pages after the one with ``marker``."""
    found = [n for n, text in enumerate(texts, start=1) if marker in text]
    if len(found) != 1:
        sys.exit(f"{marker!r} is on {len(found)} pages instead of one: update PAGES")
    page = found[0] + offset
    if offset and len(texts[page - 1].split()) > 2:  # only "Page N"
        sys.exit(f"page {page}, after {marker!r}, is not a chart: update PAGES")
    return page


def write_images(pdf: Path, pdftoppm: str) -> list[Path]:
    """Render the README's pages next to ``pdf``."""
    texts = [page.extract_text() for page in PdfReader(pdf).pages]
    images = []
    for name, (marker, offset) in PAGES.items():
        page = str(page_number(texts, marker, offset))
        target = pdf.parent / name
        options = ["-png", "-singlefile", "-r", str(DPI), "-f", page, "-l", page]
        subprocess.run([pdftoppm, *options, str(pdf), str(target.with_suffix(""))], check=True)
        images.append(target)
    return images


def main() -> None:
    pdftoppm = shutil.which("pdftoppm")
    if pdftoppm is None:
        sys.exit("pdftoppm not found: install Poppler (brew install poppler, or poppler-utils)")
    with tempfile.TemporaryDirectory() as folder:
        pdf = write_pdf(Path(folder))
        for path in [pdf, *write_images(pdf, pdftoppm)]:
            shutil.copyfile(path, EXAMPLES / path.name)
            print(f"wrote examples/{path.name} ({path.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
