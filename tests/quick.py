"""A small, fast analysis on Yahoo-only fakes: a few positions, few simulations."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from insidefolio.config.models import AppConfig
from insidefolio.pipeline import PortfolioAnalysis, run_analysis
from insidefolio.testing.fakes import FakeHttp, FakeYahoo, activate
from insidefolio.testing.synthetic import SyntheticMarket

END = date(2025, 6, 30)
FUND, STOCK = "IE00B4L5Y983", "IT0003132476"
FUND_TICKER, STOCK_TICKER = "EUNL.DE", "ENI.MI"
FACTORS = {"market_proxy": "MKT.DE", "proxies": {"Value": "VAL.DE", "Size": "SIZ.DE"}}


def walk(seed: int, start: str = "2014-01-02", end: date = END, last: float = 100.0) -> pd.Series:
    """A daily price series that ends at ``last``."""
    days = pd.bdate_range(start, end)
    steps = np.random.default_rng(seed).normal(0.0003, 0.009, len(days))
    path = np.exp(np.cumsum(steps))
    return pd.Series(path / path[-1] * last, index=days)


def series() -> dict[str, pd.Series]:
    """Everything the quick configuration asks for."""
    names = (FUND_TICKER, STOCK_TICKER, "MKT.DE", "VAL.DE", "SIZ.DE")
    return {name: walk(i) for i, name in enumerate(names, 1)}


def config(tmp_path: Path, **sections: Any) -> AppConfig:
    model = {
        "lookthrough": {"enabled": False, "holdings_dir": str(tmp_path / "holdings")},
        "monte_carlo": {"n_simulations": 200, "n_simulations_multivariate": 200},
        "frontier": {"n_portfolios": 200},
        "factors": FACTORS,
        "stress": {"market_proxy": "MKT.DE", "historical": [], "parametric": []},
        **sections.pop("model", {}),
    }
    sources = {
        "fx_from_ecb": False,
        "etf_price_sources": ["yahoo"],
        "borsa_italiana": {"enabled": False},
        **sections.pop("sources", {}),
    }
    instruments = {
        FUND: {"ticker": FUND_TICKER, "bounds": [0, 1]},
        STOCK: {"ticker": STOCK_TICKER, "bounds": [0, 1], "security_type": "common_stock"},
    }
    return AppConfig.model_validate(
        {"instruments": instruments, "model": model, "sources": sources, **sections}
    )


def line(isin: str, value: float | None, quantity: float, cost: float, **extra: Any) -> Any:
    row = {"instrument": isin, "isin": isin, "quantity": quantity, "avg_cost": cost, **extra}
    return row if value is None else {**row, "market_value": value}


def write(tmp_path: Path, *lines: Any, extracted: date = END) -> Path:
    path = tmp_path / "portfolio.json"
    body = {"extracted_at": f"{extracted}T12:00:00Z", "cash": 0, "positions": list(lines)}
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def yahoo(prices: dict[str, pd.Series], currencies: dict[str, str] | None = None) -> FakeYahoo:
    declared = {t: "EUR" for t in prices if not t.endswith("=X")} | (currencies or {})
    return FakeYahoo(SyntheticMarket(end=END), extra=prices, currencies=declared)


def analyse(
    path: Path, cfg: AppConfig, source: FakeYahoo, as_of: date | None = None
) -> PortfolioAnalysis:
    with activate(source, FakeHttp()):
        return run_analysis(cfg, path, as_of=as_of)
