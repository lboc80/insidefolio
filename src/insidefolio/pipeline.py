"""End-to-end orchestration: import → prices → every analysis.

This is the one place in the package that is allowed to know about all of
``config``, ``importers``, ``prices``, ``models``, ``fixed_income`` and
``risk`` at once. Everything it calls is a pure, already-tested function or a
thin, injectable price provider; this module's own job is just correct
wiring and one round of live-network fetching.

Positions are keyed by ISIN everywhere `config.instruments`/`config.bonds`
are consulted, and by ticker everywhere else (matching the legacy script and
every Phase 1-3 regression test, which compare against a ticker-keyed
fixture). The switch happens once, right after the portfolio is imported and
classified.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from math import isfinite
from pathlib import Path
from typing import cast

import numpy as np
import pandas as pd

from insidefolio.config.loader import ConfigError
from insidefolio.config.models import (
    AppConfig,
    BondConfig,
    FrontierScenario,
    InstrumentConfig,
)
from insidefolio.diagnostics import Diagnostics
from insidefolio.fixed_income.duration import modified_duration
from insidefolio.fixed_income.horizon import rate_between, years_to_maturity
from insidefolio.fixed_income.settlement import settlement_date
from insidefolio.fixed_income.ytm import yield_to_maturity
from insidefolio.importers.standard import load_portfolio
from insidefolio.instruments.borsa_italiana import BorsaItaliana
from insidefolio.instruments.currency import FundCurrency, fund_currency, quote_currency
from insidefolio.instruments.resolver import (
    IsinResolver,
    overrides_from_config,
    types_from_config,
)
from insidefolio.lookthrough.aggregate import (
    DIRECT_COLUMNS,
    Concentration,
    CoverageSummary,
    FundInput,
    build_lookthrough,
    by_company,
    concentration_metrics,
    coverage_summary,
    held_directly_and_in_funds,
)
from insidefolio.lookthrough.base import HttpGet
from insidefolio.lookthrough.currency import exposure_from_holdings
from insidefolio.lookthrough.facts_cache import CachedFacts
from insidefolio.lookthrough.fetch import holdings_for_instrument
from insidefolio.lookthrough.issuers import etfcompare
from insidefolio.lookthrough.overlap import (
    OverlapSummary,
    overlap_summary,
    pairwise_overlap,
    venn_geometry,
)
from insidefolio.lookthrough.stocks import CachedProfiles, StockProfile, stock_holdings
from insidefolio.models import black_litterman, frontier, mean_variance
from insidefolio.models.black_litterman import BlackLittermanResult, ResolvedView
from insidefolio.models.blend import (
    BlendResult,
    BondEffect,
    FixedIncomePosition,
    aggregate_fixed_income,
    blend_with_fixed_income,
    bond_effect,
)
from insidefolio.models.covariance import ledoit_wolf
from insidefolio.models.frontier import FrontierPoints
from insidefolio.models.mean_variance import MeanVarianceResult, NetOfTaxResult
from insidefolio.models.money_market import money_market_yield
from insidefolio.portfolio.aggregate import (
    bond_values as portfolio_bond_values,
)
from insidefolio.portfolio.aggregate import (
    classify,
    derive_bounds,
    feasible,
    fund_values,
    mark_to_market,
)
from insidefolio.portfolio.infer import (
    complete_config,
    is_bond_like,
    position_size,
    with_listing,
)
from insidefolio.portfolio.schema import Portfolio, Position
from insidefolio.portfolio.tax import position_gains, sale_tax, tax_rates
from insidefolio.prices.base import Interval, Period, PriceSeries
from insidefolio.prices.cache import SeriesCache
from insidefolio.prices.ecb import EcbFxProvider
from insidefolio.prices.fx import (
    SUBUNITS,
    cross_to_eur,
    eurusd,
    series_currency,
    valid_rate,
    yahoo_rate_symbol,
)
from insidefolio.prices.fx import to_eur as fx_to_eur
from insidefolio.prices.http import http_get
from insidefolio.prices.justetf import JustEtfProvider
from insidefolio.prices.panel import (
    FILL_DAYS,
    HistoryWindow,
    SeriesFetcher,
    ToEur,
    estimation_panel,
    filled_panel,
    history_starts,
    model_panel,
    short_histories,
)
from insidefolio.prices.resample import cut_and_resample, up_to
from insidefolio.prices.splice import build_extended_panel, extend_with_proxy
from insidefolio.prices.yahoo import YahooProvider
from insidefolio.risk.currency import exposure as currency_exposure
from insidefolio.risk.currency import exposure_metrics as currency_exposure_metrics
from insidefolio.risk.decomposition import decompose, diversification_metrics
from insidefolio.risk.drawdown import PortfolioDrawdown, analyse_panel
from insidefolio.risk.factors import factor_betas
from insidefolio.risk.montecarlo import (
    MonteCarloParameters,
    MonteCarloSummary,
    NoCommonHistoryError,
    NotEnoughHistoryError,
    estimate_parameters,
    market_history,
    simulate_bootstrap,
    simulate_gbm,
    simulate_multivariate,
    summarise,
)
from insidefolio.risk.rolling import RollingWindow, rolling_metrics
from insidefolio.risk.stress import (
    FactorSensitivities,
    StressResult,
    estimate_betas,
    estimate_factor_sensitivities,
    historical_replay,
    run_historical,
    run_parametric,
    uncovered_weights,
)

__all__ = [
    "STAGES",
    "LookthroughSection",
    "PortfolioAnalysis",
    "ProgressCallback",
    "fetch_fund_holdings",
    "run_analysis",
    "run_lookthrough",
]

ProgressCallback = Callable[[str], None]
"""Called with a short English label before each stage starts (for a CLI
progress indicator); may be ``None``."""


# ------------------------------------------------------------------ result
@dataclass(frozen=True)
class ReconciledBond:
    """One held bond with its config and computed YTM/duration.

    ``ytm`` is ``None`` when no yield prices the bond at its value (a warning
    says so); the bond then earns the risk-free rate."""

    isin: str
    config: BondConfig
    market_value: float
    ytm: float | None
    modified_duration: float
    vol: float
    years_to_maturity: float = 0.0


@dataclass(frozen=True)
class StressSection:
    replay: dict[str, dict[str, tuple[float | None, str]]]
    uncovered: dict[str, tuple[list[str], float]]
    betas: dict[str, float]
    historical: list[StressResult]
    parametric: list[StressResult]
    factor_sensitivities: dict[str, FactorSensitivities]
    """Per parametric scenario name, for scenarios that carry a factor shock."""


@dataclass(frozen=True)
class MonteCarloSection:
    parameters: MonteCarloParameters
    invested_capital: float
    trajectories: dict[str, np.ndarray]
    summaries: dict[str, MonteCarloSummary]


@dataclass(frozen=True)
class ScenarioResult:
    """One what-if reallocation on the frontier."""

    name: str
    metrics: tuple[float, float, float] | None
    """``(ret, vol, sharpe)`` gross of tax; ``None`` when the scenario was skipped."""
    info: str
    tax: float = 0.0
    """Tax on the gains realised by the sales, EUR."""
    out_of_bounds: tuple[str, ...] = ()
    """Weights outside the bounds: such a scenario is a free comparison, not
    an admissible allocation."""
    delta_sharpe: float | None = None


@dataclass(frozen=True)
class FrontierSection:
    mu: pd.Series
    cov: pd.DataFrame
    current: tuple[float, float, float]
    points: FrontierPoints
    scenarios: list[ScenarioResult]


@dataclass(frozen=True)
class TaxAwareSection:
    """Mean-variance net of the tax cost of selling (gross return/Sharpe; the
    cost is in the objective)."""

    result: NetOfTaxResult
    current_weights: dict[str, float]
    gain_per_euro: dict[str, float]
    tax_rate: dict[str, float]
    tax_due: float
    """Tax to pay on the implied sales, EUR."""
    turnover: float
    """Share of the sleeve that moves."""


@dataclass(frozen=True)
class LookthroughSection:
    """What the funds hold, aggregated: companies, countries, sectors,
    concentration and overlap."""

    rows: pd.DataFrame
    coverage: pd.DataFrame
    coverage_summary: CoverageSummary
    companies: pd.DataFrame
    concentration: Concentration
    pairs: pd.DataFrame
    """Pairs of funds with companies in common (single stocks are not funds)."""
    venn: pd.DataFrame
    overlap: OverlapSummary | None
    """Companies held through more than one position, single stocks included."""
    direct: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=list(DIRECT_COLUMNS)))
    """Companies held both as a single stock and inside funds (see
    :func:`~insidefolio.lookthrough.aggregate.held_directly_and_in_funds`)."""


@dataclass(frozen=True)
class PortfolioAnalysis:
    """Everything one run of the suite produces."""

    portfolio: Portfolio
    as_of: date
    total_value: float
    tickers: list[str]
    values: dict[str, float]
    """Fund values, ticker-keyed, CSV order."""
    bond_values: dict[str, float]
    """ISIN-keyed."""
    bounds: dict[str, tuple[float, float]]
    """Ticker-keyed."""
    bonds: list[ReconciledBond]
    mean_variance: MeanVarianceResult
    mean_variance_blend: BlendResult
    mean_variance_net_of_tax: TaxAwareSection | None
    mean_variance_net_of_tax_blend: BlendResult | None
    black_litterman: BlackLittermanResult
    black_litterman_blend: BlendResult
    risk_decomposition: pd.DataFrame
    portfolio_vol: float
    diversification: dict[str, float]
    bond_effect: BondEffect
    drawdown_by_asset: pd.DataFrame
    drawdown_portfolio: PortfolioDrawdown
    portfolio_value: pd.Series
    """Buy-and-hold value of the fund sleeve over the full history (for the
    underwater chart)."""
    rolling: dict[int, RollingWindow | None]
    currency_exposure: dict[str, float]
    currency_metrics: dict[str, float]
    factor_beta: dict[str, float]
    stress: StressSection
    monte_carlo: MonteCarloSection | None
    """``None`` when the prices cover too few months (see ``diagnostics``)."""
    frontier: FrontierSection
    lookthrough: LookthroughSection | None = None
    """``None`` when disabled, when no equity fund is left, or when the
    itemised holdings cover too little of the equity (see ``diagnostics``)."""
    diagnostics: Diagnostics = field(default_factory=Diagnostics)
    left_out_value: float = 0.0
    """Value of the positions that could not be analysed; ``total_value`` and
    every figure are about the rest."""
    stocks: frozenset[str] = frozenset()
    """The tickers among ``tickers`` that are single stocks, not funds."""
    model_history: HistoryWindow | None = None
    """The dates of the panel the optimisations are estimated on (at most
    ``history_years``, from the latest first price on)."""
    full_history: HistoryWindow | None = None
    """The dates of the full common history: drawdown, rolling windows and the
    volatility of the current sleeve."""

    @property
    def funds(self) -> list[str]:
        """The tickers that are funds, CSV order."""
        return [t for t in self.tickers if t not in self.stocks]


MIN_PRICES = 30
"""Daily prices below which a fund cannot be analysed (about six weeks)."""


# ------------------------------------------------------------------ entry point
STAGES: tuple[str, ...] = (
    "Importing portfolio",
    "Connecting to price sources",
    "Building the 10-year price panel",
    "Building the full-history price panel",
    "Reconciling fixed income",
    "Mean-variance optimisation",
    "Black-Litterman optimisation",
    "Decomposing risk",
    "Analysing drawdown and rolling metrics",
    "Aggregating currency exposure",
    "Estimating factor exposure",
    "Running the stress test",
    "Running Monte Carlo simulations",
    "Computing the efficient frontier",
    "Looking through the holdings",
    "Done",
)
"""The labels ``run_analysis`` passes to ``progress``, in order."""


def run_analysis(
    config: AppConfig,
    portfolio_path: str | Path,
    as_of: date | None = None,
    progress: ProgressCallback | None = None,
) -> PortfolioAnalysis:
    """Run every analysis on the portfolio in ``portfolio_path``.

    Fetches live prices unless the caller has patched the network (see
    ``insidefolio.testing.fakes.activate`` for tests). ``as_of``
    defaults to the portfolio's extraction date, else today.
    """
    diagnostics = Diagnostics()

    def stage(label: str) -> None:
        if progress is not None:
            progress(label)

    stage("Importing portfolio")
    bonds_by_hand = config.bond_isins
    raw, config = infer_configuration(config, portfolio_path, diagnostics, as_of)
    resolved_as_of = _resolve_as_of(as_of, raw)

    stage("Connecting to price sources")
    held = [p.isin for p in raw.positions if p.isin in config.instruments]
    isin_by_ticker, ticker_by_isin = _ticker_maps(config, held)
    held_tickers = [ticker_by_isin[isin] for isin in held]
    fetcher = _build_sources(config, held_tickers, isin_by_ticker, resolved_as_of, diagnostics)
    for ticker in held_tickers:
        fetcher.fetch(ticker)  # before any conversion waits for the ECB rate
    usable = {
        isin: _with_history(fetcher, config.instruments[isin], ticker_by_isin[isin], config)
        for isin in held
    }
    config = config.model_copy(
        update={
            "instruments": {**config.instruments, **{i: c for i, c in usable.items() if c}},
        }
    )
    unpriced = {
        isin: _fx_gap(fetcher, ticker_by_isin[isin], config)
        for isin, instrument in usable.items()
        if instrument is None
    }
    configured = config  # with the entries of what is not analysed, for the keys that name it
    raw, config, left_out_value = _leave_out(raw, config, unpriced, diagnostics)
    portfolio = classify(raw, config, diagnostics)

    fund_values_isin = fund_values(portfolio)
    if not fund_values_isin:
        raise ValueError(
            "the portfolio holds no fund or single stock to analyse, and at least one is needed:"
            " bonds and cash are analysed only next to them"
        )
    # From here on only the positions analysed: any other entry could share its
    # ticker with one of them, and describe it in its place.
    config = config.model_copy(
        update={"instruments": {isin: config.instruments[isin] for isin in fund_values_isin}}
    )
    isin_by_ticker, ticker_by_isin = _ticker_maps(config, fund_values_isin)
    _refuse_shared_tickers(ticker_by_isin)
    tickers = [ticker_by_isin[isin] for isin in fund_values_isin]
    values = {ticker_by_isin[isin]: v for isin, v in fund_values_isin.items()}
    bond_vals = portfolio_bond_values(portfolio)
    total_value = portfolio.total_value
    equity_total = sum(values.values())
    equity_share = equity_total / total_value if total_value else 0.0
    gains = _gains(portfolio, isin_by_ticker, fetcher, resolved_as_of, diagnostics)

    bounds_isin = derive_bounds(fund_values_isin, config)
    _check_bounds(bounds_isin, config, diagnostics)
    bounds = {ticker_by_isin[isin]: b for isin, b in bounds_isin.items()}
    cash_like_tickers = {ticker_by_isin[i] for i, c in config.instruments.items() if c.cash_like}

    proxies = {t: config.instruments[isin_by_ticker[t]].proxy for t in tickers}
    fallbacks = {t: config.instruments[isin_by_ticker[t]].proxy_fallback for t in tickers}

    stage("Building the 10-year price panel")
    model = config.model
    # Built once, after the proxy extension: both panels cut it, and the start
    # of each series tells which position shortens the common history.
    extended, _sources = build_extended_panel(
        tickers,
        fetcher.get_eur,
        proxies,
        fallbacks,
        interval="1d",
        min_months_direct=model.min_months_direct,
        use_extension=model.proxy_extension,
        diagnostics=diagnostics,
    )
    if extended is None:
        raise RuntimeError("No prices available (data source unreachable?)")
    _check_overlap(extended, model.history_years)
    panel_10y = model_panel(extended, years=model.history_years)
    weekly_10y, freq_10y = estimation_panel(panel_10y, weekly=model.weekly_covariance)
    if (weekly_10y.nunique() == 1).all():  # every share of the risk would be 0 / 0
        raise ValueError(
            "the prices of the positions never change in their common history, so their risk"
            " cannot be measured: check the listings (`ticker:`)"
        )

    stage("Building the full-history price panel")
    panel_full = model_panel(extended, years=None)
    _warn_short_histories(
        extended,
        panel_full,
        values,
        total_value,
        isin_by_ticker,
        portfolio,
        model.history_years,
        diagnostics,
    )
    weekly_full, freq_full = estimation_panel(panel_full, weekly=model.weekly_covariance)

    stage("Reconciling fixed income")
    bonds = _reconcile_bonds(
        config,
        bond_vals,
        resolved_as_of,
        model.fixed_income_vol_default,
        model.risk_free_rate,
        diagnostics,
        _nominal_rates(portfolio, config, bonds_by_hand, fetcher, resolved_as_of),
    )
    # One year of return: the blend's expected return and Sharpe are annual.
    fi_positions = [
        FixedIncomePosition(
            b.market_value,
            rate_between(b.ytm, b.years_to_maturity, 0.0, 1.0, model.risk_free_rate),
            b.vol,
        )
        for b in bonds
    ]

    cash_yields = _money_market_yields(config, fetcher, cash_like_tickers, diagnostics)
    unshrunk = _unshrunk(config, cash_like_tickers)

    stage("Mean-variance optimisation")
    mv = mean_variance.optimise(
        weekly_10y,
        bounds,
        freq_10y,
        risk_free_rate=model.risk_free_rate,
        long_term_return=model.long_term_return,
        shrink_historical=model.mu_shrink_historical,
        shrink_anchor=model.mu_shrink_anchor,
        mu_floor=model.mu_floor,
        mu_cap=model.mu_cap,
        mu_discount=model.mu_discount,
        cash_like_yields=cash_yields,
        unshrunk=unshrunk,
    )
    mv_blend = blend_with_fixed_income(
        mv.expected_return,
        mv.expected_vol,
        equity_share,
        fi_positions,
        total_value,
        model.risk_free_rate,
    )

    mv_net = None
    if model.mv_tax_cost:
        mv_net = _run_tax_aware_mv(
            config,
            gains,
            weekly_10y,
            freq_10y,
            bounds,
            values,
            tickers,
            isin_by_ticker,
            cash_yields,
            diagnostics,
        )
    mv_net_blend = None
    if mv_net is not None:
        mv_net_blend = blend_with_fixed_income(
            mv_net.result.expected_return,
            mv_net.result.expected_vol,
            equity_share,
            fi_positions,
            total_value,
            model.risk_free_rate,
        )

    stage("Black-Litterman optimisation")
    last_prices = {
        isin: _last_close(fetcher, ticker_by_isin.get(isin, "")) for isin in fund_values_isin
    }
    _warn_not_converted(
        fetcher,
        portfolio,
        last_prices,
        ticker_by_isin,
        config.sources.ticker_currency_overrides,
        diagnostics,
    )
    price_sources = {
        isin: fetcher.price_source_by_ticker.get(t, "")
        for isin, t in ((i, ticker_by_isin[i]) for i in fund_values_isin)
    }
    mtm_isin = mark_to_market(portfolio, last_prices, diagnostics, price_sources)
    current_values = {ticker_by_isin[isin]: v for isin, v in mtm_isin.items()}
    views = _resolve_views(configured, ticker_by_isin, diagnostics)
    bl_cfg = model.black_litterman
    benchmark_ticker = None
    if bl_cfg.benchmark is not None:
        benchmark_ticker = _ticker_for_key(
            configured, bl_cfg.benchmark, ticker_by_isin, diagnostics
        )
    if (
        bl_cfg.prior == "capm"
        and benchmark_ticker is None
        and not _said_ambiguous(bl_cfg.benchmark, diagnostics)
    ):
        diagnostics.warn(
            "bl_benchmark_not_held",
            f"The benchmark of the Black-Litterman prior, {bl_cfg.benchmark}, is not among the"
            " positions analysed: the prior starts from the current weights instead",
            benchmark=bl_cfg.benchmark,
        )
    bl = black_litterman.optimise(
        weekly_10y,
        bounds,
        current_values,
        views,
        freq_10y,
        delta=bl_cfg.delta,
        prior_rf=model.risk_free_rate if bl_cfg.prior_rf is None else bl_cfg.prior_rf,
        risk_free_rate=model.risk_free_rate,
        prior_mode=bl_cfg.prior,
        benchmark=benchmark_ticker,
        omega_method=bl_cfg.omega_method,
        unshrunk=unshrunk,
    )
    bl_blend = blend_with_fixed_income(
        bl.expected_return,
        bl.expected_vol,
        equity_share,
        fi_positions,
        total_value,
        model.risk_free_rate,
    )

    stage("Decomposing risk")
    cov_full = ledoit_wolf(weekly_full, freq_full, unshrunk)
    decomp_df, port_vol, weights_arr, asset_vols = decompose(cov_full, values)
    diversification = diversification_metrics(decomp_df, weights_arr, asset_vols, port_vol)
    bond_eff = bond_effect(port_vol, equity_share, fi_positions, total_value)

    stage("Analysing drawdown and rolling metrics")
    per_asset_dd, port_dd, port_val = analyse_panel(panel_full, values)
    rolling, _daily_returns = rolling_metrics(
        port_val, list(model.rolling_windows_months), model.risk_free_rate
    )

    stage("Aggregating currency exposure")
    fund_holdings = fetch_fund_holdings(config, values, isin_by_ticker, diagnostics=diagnostics)
    fund_names = {p.isin: p.name for p in portfolio.positions}
    currency_map = _currency_map(
        config, tickers, isin_by_ticker, fund_holdings, diagnostics, fund_names
    )
    exposure, _missing_currency = currency_exposure(values, bond_vals, currency_map)
    currency_metrics = currency_exposure_metrics(exposure, total_value)

    stage("Estimating factor exposure")
    factor_beta = _run_factors(
        config, fetcher, tickers, isin_by_ticker, values, cash_like_tickers, diagnostics
    )

    def ticker_for_key(key: str) -> str | None:
        return _ticker_for_key(configured, key, ticker_by_isin, diagnostics)

    stage("Running the stress test")
    stress = _run_stress(
        config,
        fetcher,
        tickers,
        proxies,
        fallbacks,
        values,
        bond_vals,
        bonds,
        cash_like_tickers,
        diagnostics,
        total_value,
        ticker_for_key,
    )

    stage("Running Monte Carlo simulations")
    monte_carlo = _run_montecarlo(
        config,
        fetcher,
        tickers,
        proxies,
        fallbacks,
        values,
        bond_vals,
        bonds,
        equity_total,
        total_value,
        cash_yields,
        resolved_as_of,
        diagnostics,
    )

    stage("Computing the efficient frontier")
    frontier_section = _run_frontier(
        config,
        gains,
        weekly_10y,
        freq_10y,
        bounds,
        values,
        tickers,
        isin_by_ticker,
        cash_yields,
        ticker_for_key,
        diagnostics,
    )

    stage("Looking through the holdings")
    lookthrough = run_lookthrough(
        config,
        values,
        total_value,
        isin_by_ticker,
        benchmark=benchmark_ticker,
        fetched=fund_holdings,
        diagnostics=diagnostics,
    )

    stage("Done")
    return PortfolioAnalysis(
        portfolio=portfolio,
        as_of=resolved_as_of,
        total_value=total_value,
        tickers=tickers,
        values=values,
        bond_values=bond_vals,
        bounds=bounds,
        bonds=bonds,
        mean_variance=mv,
        mean_variance_blend=mv_blend,
        mean_variance_net_of_tax=mv_net,
        mean_variance_net_of_tax_blend=mv_net_blend,
        black_litterman=bl,
        black_litterman_blend=bl_blend,
        risk_decomposition=decomp_df,
        portfolio_vol=port_vol,
        diversification=diversification,
        bond_effect=bond_eff,
        drawdown_by_asset=per_asset_dd,
        drawdown_portfolio=port_dd,
        portfolio_value=port_val,
        rolling=rolling,
        currency_exposure=exposure,
        currency_metrics=currency_metrics,
        factor_beta=factor_beta,
        stress=stress,
        monte_carlo=monte_carlo,
        frontier=frontier_section,
        lookthrough=lookthrough,
        diagnostics=diagnostics,
        left_out_value=left_out_value,
        stocks=frozenset(t for t in tickers if _is_stock(config, isin_by_ticker, t)),
        model_history=HistoryWindow.of(panel_10y),
        full_history=HistoryWindow.of(panel_full),
    )


# ------------------------------------------------------------------ helpers
def _warn_short_histories(
    extended: pd.DataFrame,
    panel_full: pd.DataFrame,
    values: Mapping[str, float],
    total_value: float,
    isin_by_ticker: Mapping[str, str],
    portfolio: Portfolio,
    history_years: int,
    diagnostics: Diagnostics,
) -> None:
    """A warning for each position whose late first price cuts the history
    every position is measured on (see :func:`~insidefolio.prices.panel.short_histories`).

    The start is the one after the proxy extension: a young fund with a proxy
    is measured from the proxy's start, one without from its own. It is told
    apart from the start of the common history, which the latest position sets.
    """
    names = {p.isin: p.name for p in portfolio.positions}
    window = HistoryWindow.of(panel_full)
    end = pd.Timestamp(panel_full.index[-1])
    for cut in short_histories(history_starts(extended), end):
        without = HistoryWindow(cut.start_without.date(), window.end)
        isin = isin_by_ticker.get(cut.ticker, "")
        share = values.get(cut.ticker, 0.0) / total_value if total_value else 0.0
        code = "history_cut_short_together" if cut.together else "history_cut_short"
        together = f" and without {', '.join(cut.together)}" if cut.together else ""
        diagnostics.warn(
            code,
            f"{names.get(isin) or cut.ticker} ({cut.ticker}, {share:.1%} of the portfolio) has "
            f"prices only from {cut.start.date()}. The common history of all positions starts on "
            f"{window.start}: covariance, drawdown and rolling windows rest on "
            f"{window.months:.0f} months. Without it{together} the history would start on "
            f"{without.start} ({without.months:.0f} months). The optimisations use at most the "
            f"last {history_years} years of it.",
            ticker=cut.ticker,
            isin=isin,
            name=names.get(isin) or cut.ticker,
            weight=f"{share:.1%}",
            start=cut.start.date().isoformat(),
            common_start=window.start.isoformat(),
            start_without=without.start.isoformat(),
            months=f"{window.months:.0f}",
            months_without=f"{without.months:.0f}",
            together=list(cut.together),
            years=history_years,
        )


def _is_stock(config: AppConfig, isin_by_ticker: Mapping[str, str], ticker: str) -> bool:
    instrument = config.instruments.get(isin_by_ticker.get(ticker, ticker))
    return instrument is not None and instrument.is_stock


def _equity_values(config: AppConfig, values: dict[str, float]) -> dict[str, float]:
    """The fund positions that are looked through: not the cash-like funds,
    nor those known to hold bonds, commodities or anything but equity."""
    excluded = {c.ticker for c in config.instruments.values() if c.cash_like and c.ticker}
    excluded |= set(_not_equity(config, values))
    return {t: v for t, v in values.items() if t not in excluded}


def _not_equity(config: AppConfig, values: dict[str, float]) -> list[str]:
    """The funds held, other than cash-like ones, whose asset class is not equity."""
    return [
        c.ticker
        for c in config.instruments.values()
        if c.ticker in values and not c.cash_like and c.asset_class not in (None, "equity")
    ]


def fetch_fund_holdings(
    config: AppConfig,
    values: dict[str, float],
    isin_by_ticker: dict[str, str],
    *,
    get: HttpGet = http_get,
    now: Callable[[], datetime] = datetime.now,
    diagnostics: Diagnostics | None = None,
    profiles: Callable[[str, Sequence[str]], StockProfile | None] | None = None,
) -> list[FundInput]:
    """The holdings of every looked-through fund (empty when the look-through
    is disabled). Shared by the currency exposure and :func:`run_lookthrough`
    so nothing is downloaded twice. A single stock is looked through as
    itself, from its company profile (``profiles``, by default Yahoo's,
    cached next to the holdings; see :mod:`insidefolio.lookthrough.stocks`)."""
    cfg = config.model.lookthrough
    if not cfg.enabled:
        return []
    funds: list[FundInput] = []
    if profiles is None:
        profiles = CachedProfiles(Path(cfg.holdings_dir) / "stocks.json", cfg.cache_days)
    for ticker, value in _equity_values(config, values).items():
        isin = isin_by_ticker.get(ticker, ticker)
        instrument = config.instruments.get(isin)
        if instrument is not None and instrument.is_stock and not instrument.holdings_sources:
            # a stock holds itself (a holdings file the user configured still wins)
            listings = [ticker, *instrument.ticker_alternatives]
            profile = profiles(isin, listings)
            name = instrument.label or ticker
            funds.append(
                FundInput(ticker, value, stock_holdings(ticker, isin, name, profile, diagnostics))
            )
            continue
        held = holdings_for_instrument(
            ticker,
            isin,
            instrument.holdings_sources if instrument else [],
            holdings_dir=Path(cfg.holdings_dir),
            cache_days=cfg.cache_days,
            get=get,
            now=now,
            reject_countries=instrument.holdings_reject_countries if instrument else (),
            # etfcompare knows funds only
            use_default_chain=instrument is None or not instrument.is_stock,
            diagnostics=diagnostics,
        )
        funds.append(FundInput(ticker, value, held))
    return funds


def run_lookthrough(
    config: AppConfig,
    values: dict[str, float],
    total_value: float,
    isin_by_ticker: dict[str, str],
    *,
    benchmark: str | None = None,
    fetched: Sequence[FundInput] | None = None,
    get: HttpGet = http_get,
    now: Callable[[], datetime] = datetime.now,
    diagnostics: Diagnostics | None = None,
) -> LookthroughSection | None:
    """Look through the equity funds to the companies, countries and sectors
    behind them, and measure concentration and overlap.

    ``values`` are all fund positions (ticker-keyed); cash-like funds count
    for the concentration between funds but are not looked through. Returns
    ``None`` (with a diagnostic) when the look-through is disabled, there is
    no equity fund, or the itemised holdings cover less of the equity than
    ``lookthrough.min_coverage``: companies, countries and sectors would not
    be representative.
    """
    diag = diagnostics if diagnostics is not None else Diagnostics()
    cfg = config.model.lookthrough
    if not cfg.enabled:
        return None
    if not_equity := _not_equity(config, values):
        tickers = ", ".join(not_equity)
        diag.info(
            "lookthrough_not_equity",
            f"{tickers}: not equity funds, so they are outside the look-through; its"
            " percentages of the equity are about the other funds.",
            tickers=tickers,
        )
    if not _equity_values(config, values):
        diag.info("lookthrough_no_equity", "No equity fund to look through.")
        return None
    funds = (
        list(fetched)
        if fetched is not None
        else fetch_fund_holdings(config, values, isin_by_ticker, get=get, now=now, diagnostics=diag)
    )

    rows, coverage = build_lookthrough(funds)
    summary = coverage_summary(coverage)
    if summary.fraction < cfg.min_coverage:
        diag.warn(
            "lookthrough_low_coverage",
            f"Holdings cover only {summary.fraction:.0%} of the equity "
            f"(minimum {cfg.min_coverage:.0%}): companies, countries and sectors "
            "would not be representative, so they are skipped.",
            coverage=summary.fraction,
            minimum=cfg.min_coverage,
        )
        return None

    # a stock is not a fund: it has no overlap with the funds, only companies in common
    stocks = {t for t in values if _is_stock(config, isin_by_ticker, t)}
    companies = by_company(rows, stocks)
    concentration = concentration_metrics(
        values,
        rows,
        companies,
        total_value,
        highlight_patterns=cfg.highlight_group.patterns,
        benchmark=benchmark,
    )
    pairs, _ = pairwise_overlap(rows[~rows["fund"].isin(stocks)])
    return LookthroughSection(
        rows=rows,
        coverage=coverage,
        coverage_summary=summary,
        companies=companies,
        concentration=concentration,
        pairs=pairs,
        venn=venn_geometry(pairs),
        overlap=overlap_summary(rows, stocks),
        direct=held_directly_and_in_funds(rows, stocks),
    )


def infer_configuration(
    config: AppConfig,
    portfolio_path: str | Path,
    diagnostics: Diagnostics,
    as_of: date | None = None,
) -> tuple[Portfolio, AppConfig]:
    """Read the portfolio and complete ``config`` with what its file implies.

    Returns the raw portfolio and the configuration with an inferred entry for
    every fund ``config`` does not describe (see
    :func:`insidefolio.portfolio.infer.complete_config`). A position without
    a value gets the one of ``as_of`` (default: the extraction date, else today).
    """
    raw = load_portfolio(portfolio_path)
    raw = _value_from_market(raw, config, diagnostics, as_of)
    resolver = IsinResolver(
        config.sources.openfigi,
        overrides_from_config(config),
        cache_file=_ticker_cache(config),
        diagnostics=diagnostics,
        types=types_from_config(config),
    )
    lookthrough = config.model.lookthrough
    facts = CachedFacts(
        Path(lookthrough.holdings_dir) / "facts.json", lookthrough.cache_days, etfcompare.fund_facts
    )
    listed = None
    if config.sources.borsa_italiana.enabled:
        listed = BorsaItaliana(
            Path(lookthrough.holdings_dir) / "bonds.json", config.sources.borsa_italiana.cache_days
        )
    return raw, complete_config(config, raw, resolver, diagnostics, facts=facts, listed=listed)


def _value_from_market(
    raw: Portfolio, config: AppConfig, diagnostics: Diagnostics, as_of: date | None = None
) -> Portfolio:
    """Give a value to the positions that come without one.

    A portfolio typed into the web page has a quantity and an average cost but
    no value. A fund is worth its quantity at the last market price in euro
    (see :func:`_last_price_in_eur`); a bond, which has no such price here, is
    worth its nominal at its average cost (a price per 100). A fund with no
    price, or with a price that cannot be converted to euro, is valued at
    cost, with a warning. The cost is in the currency of the line, and is
    converted at the rate of the analysis date; without a rate the position has
    no value in euro and is left out. Positions that already have a value, or
    no average cost, are left as they are.
    """
    unvalued = [p for p in raw.positions if p.value <= 0 and p.quantity > 0 and p.average_cost]
    if not unvalued:
        return raw

    # Its own resolver and diagnostics: the analysis proper resolves the same
    # ISINs again (from the cache this fills) and reports what it finds.
    resolver = IsinResolver(
        config.sources.openfigi,
        overrides_from_config(config),
        cache_file=_ticker_cache(config),
        diagnostics=Diagnostics(),
        types=types_from_config(config),
    )
    tickers: dict[str, str] = {}
    to_resolve: list[str] = []
    for p in unvalued:
        configured = config.instruments.get(p.isin)
        if p.isin in config.bond_isins or is_bond_like(p.name):
            continue
        if configured is not None and configured.ticker is not None:
            tickers[p.isin] = configured.ticker
        else:
            to_resolve.append(p.isin)
    tickers.update({i: t for i, t in resolver.resolve_many(to_resolve).items() if t})

    as_of = _resolve_as_of(as_of, raw)
    last: dict[str, _Quote | None] = {}
    fetcher: SeriesFetcher | None = None
    if tickers:
        isin_by_ticker = {t: i for i, t in tickers.items()}
        instruments = {
            i: with_listing(config.instruments.get(i) or InstrumentConfig(), i, t, resolver)
            for i, t in tickers.items()
        }
        known = config.model_copy(update={"instruments": {**config.instruments, **instruments}})
        fetcher = _build_sources(known, list(isin_by_ticker), isin_by_ticker, as_of, Diagnostics())
        overrides = config.sources.ticker_currency_overrides
        last = {i: _last_price_in_eur(fetcher, t, overrides) for i, t in tickers.items()}

    valued: dict[str, Position] = {}
    left: list[Position] = []
    for p in unvalued:
        cost = float(p.average_cost or 0.0)
        is_bond = p.isin not in tickers and (
            p.isin in config.bond_isins or is_bond_like(p.name) or p.isin in resolver.bonds
        )
        quote = last.get(p.isin)
        rate: float | None = 1.0
        if p.currency != "EUR" and (is_bond or quote is None or not quote.eur):
            if fetcher is None:
                fetcher = _build_sources(config, [], {}, as_of, Diagnostics())
            rate = _eur_per_unit(fetcher, p.currency, as_of)
        if rate is None:
            left.append(p)
            diagnostics.warn(
                "position_without_value",
                f"{p.name} ({p.isin}): the file gives no market value, its average cost is in"
                f" {p.currency} and there is no exchange rate to convert it to euro, so it is"
                " left out; add its `market_value` in euro to include it",
                isin=p.isin,
                name=p.name,
                currency=p.currency,
            )
            continue
        if is_bond:
            value, price = round(p.quantity * cost * rate / 100.0, 2), cost
            diagnostics.info(
                "bond_valued_at_cost",
                f"{p.name} ({p.isin}): valued at its average cost, EUR {value:,.2f}; "
                "a bond has no market price here, so its real value may differ.",
                isin=p.isin,
                name=p.name,
                value=f"{value:,.2f}",
            )
        elif quote is not None and quote.eur is not None and quote.eur > 0:
            value, price = round(p.quantity * quote.eur, 2), quote.eur
        elif quote is not None:
            value, price = round(p.quantity * cost * rate, 2), cost
            shown = quote.currency or "unknown"
            diagnostics.warn(
                "fund_valued_at_cost_fx",
                f"{p.name} ({p.isin}): its market price is in {shown} and cannot be converted"
                f" to euro, so it is valued at its average cost, EUR {value:,.2f}.",
                isin=p.isin,
                name=p.name,
                value=f"{value:,.2f}",
                currency=shown,
            )
        else:
            value, price = round(p.quantity * cost * rate, 2), cost
            diagnostics.warn(
                "fund_valued_at_cost",
                f"{p.name} ({p.isin}): no market price found, so it is valued at its "
                f"average cost, EUR {value:,.2f}.",
                isin=p.isin,
                name=p.name,
                value=f"{value:,.2f}",
            )
        valued[p.isin] = p.model_copy(update={"value": value, "price": price})
    positions = tuple(valued.get(p.isin, p) for p in raw.positions if p not in left)
    if not positions:
        raise ValueError(
            "no position has a value in euro: add the `market_value` of "
            + ", ".join(f"{p.name} ({p.isin}, {p.currency})" for p in left)
        )
    return raw.model_copy(
        update={
            "positions": positions,
            "total_value": sum(p.value for p in positions) + raw.cash,
        }
    )


def _with_history(
    fetcher: SeriesFetcher, instrument: InstrumentConfig, ticker: str, config: AppConfig
) -> InstrumentConfig | None:
    """``instrument`` when it can be analysed, else ``None``.

    What counts is the series the panel will use: in euro, as the exchange rate
    may cover only a part of the prices, and after the proxy extension. When
    the proxy itself has too little history its fallback takes its place, in
    the configuration returned.
    """
    model = config.model
    options = [instrument]
    if model.proxy_extension and instrument.proxy_fallback:
        update = {"proxy": instrument.proxy_fallback, "proxy_fallback": None}
        options.append(instrument.model_copy(update=update))
    for option in options:
        series, _ = extend_with_proxy(
            ticker,
            fetcher.get_eur,
            option.proxy if model.proxy_extension else None,
            option.proxy_fallback,
            min_months_direct=model.min_months_direct,
        )
        if _usable_days(series) >= MIN_PRICES:
            return option
    return None


def _usable_days(series: pd.Series | None) -> int:
    """The days of ``series`` the panel can use."""
    return 0 if series is None else len(filled_panel(series.to_frame()).dropna())


@dataclass(frozen=True)
class _FxGap:
    """Prices enough for the analysis, in a currency whose rate covers too few."""

    currency: str
    days: int
    """How many days of prices can be converted to euro."""

    def __str__(self) -> str:
        return f"only {self.days} days of its {self.currency} prices have an exchange rate"


def _fx_gap(fetcher: SeriesFetcher, ticker: str, config: AppConfig) -> _FxGap | None:
    """Why a position without a usable history has none: the exchange rate, or
    (``None``) the prices themselves."""
    found = fetcher.fetch(ticker)
    if found is None or _usable_days(found.series) < MIN_PRICES:
        return None
    currency = series_currency(found, config.sources.ticker_currency_overrides)
    return _FxGap(currency or "unknown", _usable_days(fetcher.get_eur(ticker)))


def _check_overlap(extended: pd.DataFrame, years: int) -> None:
    """Refuse positions that share too few days of prices to be measured
    together, though each has a history of its own: at least
    :data:`MIN_PRICES`, as for one position. The days are those of the panel of
    the optimisations, the last ``years``; the full history has them all."""
    filled = filled_panel(extended, years=years)
    days = len(filled.dropna())
    if days >= MIN_PRICES:
        return
    starts = history_starts(extended)
    ends = {str(t): pd.Timestamp(extended[t].dropna().index[-1]) for t in extended.columns}
    late, early = max(starts, key=starts.__getitem__), min(ends, key=ends.__getitem__)
    # days lost between the first and the last common price, by the position at fault
    lost = filled.loc[starts[late] : ends[early]].isna()
    if days + int(lost.any(axis=1).sum()) >= MIN_PRICES:
        gaps = lost.sum()
        reason = (
            f"{gaps.idxmax()} has no price on {gaps.max()} days in between (a last price holds"
            f" for {FILL_DAYS})"
        )
    else:
        reason = (
            f"{late} has prices only from {starts[late].date()} and {early} only until"
            f" {ends[early].date()}"
        )
    raise ValueError(
        f"the common history of the positions is too short to analyse: {days} days with a price"
        f" for each in the last {years} year{'s' if years > 1 else ''}, {MIN_PRICES} are needed."
        f" {reason}. Set another listing (`ticker:`) or a `proxy:` for one of them, or take it"
        " out of the file"
    )


def _leave_out(
    portfolio: Portfolio,
    config: AppConfig,
    unpriced: Mapping[str, _FxGap | None],
    diagnostics: Diagnostics,
) -> tuple[Portfolio, AppConfig, float]:
    """Drop the positions that cannot be analysed, so that the rest still is.

    These are the funds without prices (``unpriced``, with the gap in the
    exchange rate when that is the reason) and, when the configuration tolerates
    them (``portfolio.unknown_isin: warn``), the lines nothing describes.
    Returns the portfolio and configuration without them, and their value:
    it leaves the total too, rather than passing for cash.
    """
    for p in portfolio.positions:
        if p.isin not in unpriced:
            continue
        ticker = config.instruments[p.isin].ticker
        size = position_size(p, portfolio.total_value)
        if (gap := unpriced[p.isin]) is not None:
            diagnostics.warn(
                "fund_without_fx_history",
                f"{p.isin} ({p.name}), EUR {size['value']} ({size['share']} of the portfolio):"
                f" the prices of {ticker} are in {gap.currency} and the exchange rate covers only"
                f" {gap.days} days of them ({MIN_PRICES} are needed), so it is left out; set a"
                " listing in another currency (`ticker:`) or a `proxy:` under `instruments:` to"
                " include it",
                isin=p.isin,
                name=p.name,
                ticker=ticker,
                currency=gap.currency,
                days=gap.days,
                needed=MIN_PRICES,
                **size,
            )
            continue
        diagnostics.warn(
            "fund_without_prices",
            f"{p.isin} ({p.name}), EUR {size['value']} ({size['share']} of the portfolio):"
            f" no usable price history for {ticker}, so it is left out; set another `ticker:`,"
            " `ticker_alternatives:` or a `proxy:` under `instruments:` to include it",
            isin=p.isin,
            name=p.name,
            ticker=ticker,
            **size,
        )
    undescribed: set[str] = set()
    if config.portfolio.unknown_isin == "warn":
        described = set(config.instruments) | config.bond_isins
        undescribed = {p.isin for p in portfolio.positions if p.isin not in described}
    out = undescribed | set(unpriced)
    if not out:
        return portfolio, config, 0.0

    left = [p for p in portfolio.positions if p.isin in out]
    kept = tuple(p for p in portfolio.positions if p.isin not in out)
    instruments = {i: c for i, c in config.instruments.items() if i not in out}
    sleeve = {p.isin: p.value for p in kept if p.isin in instruments}
    if not sleeve:
        raise ValueError(
            "no usable price history for any fund: "
            + ", ".join(
                f"{p.name} ({p.isin}" + (f", {gap})" if (gap := unpriced.get(p.isin)) else ")")
                for p in left
            )
            + ". Set another listing in the configuration (ticker_alternatives) or a proxy."
        )
    config = config.model_copy(update={"instruments": instruments})
    if unpriced:
        config = _rebound(config, sleeve, diagnostics)
    value = sum(p.value for p in left)
    portfolio = portfolio.model_copy(
        update={"positions": kept, "total_value": portfolio.total_value - value}
    )
    return portfolio, config, value


def _rebound(config: AppConfig, sleeve: dict[str, float], diagnostics: Diagnostics) -> AppConfig:
    """Bounds that still make sense once funds have left the sleeve.

    Inferred bounds are recomputed around the new weights. Configured ones are
    kept unless no allocation can satisfy them any more.
    """
    around = derive_bounds(sleeve, config, mode="weight_pm")

    def with_bounds(isins: set[str], current: AppConfig) -> AppConfig:
        instruments = dict(current.instruments)
        for isin in isins:
            instruments[isin] = instruments[isin].model_copy(update={"bounds": around[isin]})
        return current.model_copy(update={"instruments": instruments})

    inferred = {str(d.context["isin"]) for d in diagnostics if d.code == "instrument_inferred"}
    config = with_bounds(inferred & set(sleeve), config)
    if config.model.bounds_mode != "fixed":
        return config
    if feasible(derive_bounds(sleeve, config).values()):
        return config
    delta = f"{config.model.bounds_delta:.0%}"
    diagnostics.warn(
        "bounds_recomputed",
        "without the positions left out the configured bounds cannot be met, so the current"
        f" weight +- {delta} is used instead",
        delta=delta,
    )
    return with_bounds(set(sleeve), config)


def _check_bounds(
    bounds: Mapping[str, tuple[float, float]], config: AppConfig, diagnostics: Diagnostics
) -> None:
    """Refuse bounds no allocation can meet, before the optimisers do.

    These are the bounds in use: those of the positions analysed, inferred ones
    included, with the money market held at its weight. The user's own are
    never changed here; the error says which ones leave no room.
    """
    if feasible(bounds.values()):
        return
    inferred = {str(d.context["isin"]) for d in diagnostics if d.code == "instrument_inferred"}
    lines = []
    for isin, (lo, hi) in bounds.items():
        instrument = config.instruments[isin]
        if instrument.cash_like and config.model.money_market_fixed_weight:
            origin = "money market, held at its weight"
        else:
            origin = "from its current weight" if isin in inferred else "configured"
        lines.append(f"\n  - {isin} ({instrument.ticker}): {lo:.1%} to {hi:.1%}, {origin}")
    low, high = (sum(b[side] for b in bounds.values()) for side in (0, 1))
    raise ConfigError(
        f"the bounds of the positions analysed cannot be met: minimums sum to {low:.0%}, maximums"
        f" to {high:.0%} (need min <= 100% <= max). Change `bounds:` under `instruments:`, or set"
        " `model.bounds_mode: weight_pm` to use the current weights:" + "".join(lines)
    )


def _ticker_cache(config: AppConfig) -> Path:
    """Where resolved tickers are remembered: the configured file, else next
    to the holdings cache."""
    configured = config.sources.openfigi.cache_file
    if configured:
        return Path(configured)
    return Path(config.model.lookthrough.holdings_dir) / "tickers.json"


def _currency_map(
    config: AppConfig,
    tickers: Sequence[str],
    isin_by_ticker: dict[str, str],
    funds: Sequence[FundInput],
    diagnostics: Diagnostics,
    names: Mapping[str, str] | None = None,
) -> dict[str, dict[str, float]]:
    """Currency exposure per ticker.

    In this order: the configured ``currency_exposure``; for a single stock,
    the currency of the company's country; the currency the
    fund describes itself in (:func:`~insidefolio.instruments.currency.
    fund_currency`: a hedge in its name, the currency of a bond or
    money-market focus, the dollar of commodities); the countries of the
    fund's holdings; else the quote currency, assumed with a warning (OTHER
    when the ticker does not tell it, e.g. a London listing).
    ``names`` are the funds' names in the portfolio file, by ISIN; the
    official name in the fund facts (``instrument.name``) is read as well.
    """
    frames = {f.ticker: f.holdings.frame for f in funds}
    out: dict[str, dict[str, float]] = {}
    for t in tickers:
        isin = isin_by_ticker[t]
        instrument = config.instruments[isin]
        if instrument.currency_exposure:
            out[t] = instrument.currency_exposure
            continue
        frame = frames.get(t)
        if instrument.is_stock and frame is not None and not frame.empty:
            # a company's currency is that of its country, as inside the funds
            out[t] = exposure_from_holdings(frame)
            continue
        own = (names or {}).get(isin)
        described = fund_currency(
            tuple(n for n in (own, instrument.name, instrument.label) if n),
            instrument.focus,
            instrument.asset_class,
            instrument.cash_like,
        )
        if described is not None:
            out[t] = {described.currency: 1.0}
            _note_fund_currency(diagnostics, t, own or instrument.label or t, described, instrument)
            continue
        if frame is not None and not frame.empty:
            out[t] = exposure_from_holdings(frame)
            diagnostics.info(
                "currency_from_holdings",
                f"{t}: currency exposure derived from the countries of its holdings",
                ticker=t,
            )
        else:
            currency = quote_currency(t, config.sources.ticker_currency_overrides)
            if currency is None:
                out[t] = {"OTHER": 1.0}
                diagnostics.warn(
                    "currency_unknown_quote",
                    f"{t}: no currency exposure, no holdings and a quote currency the ticker"
                    " does not tell; counted as 100% OTHER",
                    ticker=t,
                )
                continue
            currency = SUBUNITS.get(currency, (currency, 1.0))[0]
            out[t] = {currency: 1.0}
            diagnostics.warn(
                "currency_assumed_quote",
                f"{t}: no currency exposure and no holdings; assuming 100% {currency}"
                " (its quote currency)",
                ticker=t,
                currency=currency,
            )
    return out


def _note_fund_currency(
    diagnostics: Diagnostics,
    ticker: str,
    name: str,
    found: FundCurrency,
    instrument: InstrumentConfig,
) -> None:
    """Say which currency a fund was taken to be in, and why."""
    context = {"ticker": ticker, "name": name, "currency": found.currency}
    if found.basis == "hedged":
        message = f"{name} ({ticker}): hedged to {found.currency}, so counted 100% {found.currency}"
        diagnostics.info("currency_from_hedge", message, **context)
    elif found.basis == "focus":
        message = (
            f"{name} ({ticker}): invests in {found.currency} ({instrument.focus}),"
            f" so counted 100% {found.currency}"
        )
        diagnostics.info("currency_from_focus", message, focus=instrument.focus or "", **context)
    else:
        message = (
            f"{name} ({ticker}): commodities are priced in dollars, so counted 100% USD"
            " whatever currency it is quoted in"
        )
        diagnostics.info("currency_commodity_usd", message, **context)


def _resolve_as_of(as_of: date | None, portfolio: Portfolio) -> date:
    if as_of is not None:
        return as_of
    if portfolio.extraction_date is not None:
        return portfolio.extraction_date.date()
    return date.today()


def _ticker_maps(config: AppConfig, held: Collection[str]) -> tuple[dict[str, str], dict[str, str]]:
    """``(isin_by_ticker, ticker_by_isin)`` for the configured instruments with
    a ticker. A ``held`` one without is an error, as it cannot be priced; any
    other is an entry the portfolio does not use, such as a stock sold since."""
    ticker_by_isin: dict[str, str] = {}
    for isin, cfg in config.instruments.items():
        if cfg.ticker is None:
            if isin not in held:
                continue
            raise ValueError(
                f"{isin}: no ticker configured and none could be resolved from the ISIN;"
                " add `ticker:` to its instrument entry"
            )
        ticker_by_isin[isin] = cfg.ticker
    # held last: an entry left from a former ISIN does not take over its ticker
    by_use = sorted(ticker_by_isin, key=lambda isin: isin in held)
    return {ticker_by_isin[isin]: isin for isin in by_use}, ticker_by_isin


def _refuse_shared_tickers(ticker_by_isin: Mapping[str, str]) -> None:
    """Two positions analysed on one ticker: every result is by ticker, so one
    would hide the other."""
    isins: dict[str, list[str]] = {}
    for isin, ticker in ticker_by_isin.items():
        isins.setdefault(ticker, []).append(isin)
    shared = [f"{t} ({', '.join(same)})" for t, same in isins.items() if len(same) > 1]
    if shared:
        raise ValueError(
            f"positions with the same ticker cannot be told apart: {'; '.join(shared)}. Set"
            " another `ticker:` for one of them, or make them one line of the file"
        )


def _build_sources(
    config: AppConfig,
    tickers: Sequence[str],
    isin_by_ticker: dict[str, str],
    as_of: date,
    diagnostics: Diagnostics,
) -> SeriesFetcher:
    """The price fetcher of the run; :meth:`SeriesFetcher.get_eur` gives
    every series in euro, converted once from the currency it was served in.
    With ``as_of`` in the past, prices and rates stop there."""
    last_day = as_of if as_of < date.today() else None

    def known(rate: Callable[[Interval], pd.Series | None], interval: Interval) -> pd.Series | None:
        if last_day is None:
            return rate(interval)
        return up_to(valid_rate(rate("1d")), last_day, "max", interval)

    alternatives = {
        t: config.instruments[isin_by_ticker[t]].ticker_alternatives
        for t in tickers
        if config.instruments[isin_by_ticker[t]].ticker_alternatives
    }
    # justETF lists funds: a single stock is priced on Yahoo only, and only on
    # the listings of its own ISIN
    stocks = {
        t
        for t, isin in isin_by_ticker.items()
        if isin in config.instruments and config.instruments[isin].is_stock
    }
    yahoo = YahooProvider(diagnostics=diagnostics, alternatives=alternatives, stocks=stocks)
    funds = set(isin_by_ticker) - stocks
    justetf = JustEtfProvider(diagnostics=diagnostics) if funds else None
    ecb = None
    if config.sources.fx_from_ecb:
        cache = Path(config.model.lookthrough.holdings_dir) / "eurusd.csv"
        ecb = EcbFxProvider(diagnostics=diagnostics, cache_file=cache)
        ecb.start()  # slow download: overlap it with the price fetches
    sources = config.sources.etf_price_sources if funds else ("yahoo",)
    cache_dir = config.sources.price_cache_dir
    return SeriesFetcher(
        sources=sources,
        yahoo=yahoo,
        justetf=justetf,
        cache=SeriesCache(
            None if cache_dir is None else Path(cache_dir), config.sources.price_cache_days
        ),
        isin_by_ticker=isin_by_ticker,
        yahoo_only=stocks,
        stocks=stocks,
        spike_threshold=config.model.spike_threshold,
        diagnostics=diagnostics,
        to_eur=eur_converter(
            lambda interval: known(lambda i: eurusd(i, ecb, yahoo, diagnostics), interval),
            config.sources.ticker_currency_overrides,
            diagnostics,
            enabled=config.model.proxies_in_eur,
            cross_rate=lambda currency, interval: known(
                lambda i: _yahoo_rate(yahoo, currency, i), interval
            ),
        ),
        last_day=last_day,
        alternatives=alternatives,
    )


def eur_converter(
    eurusd_rate: Callable[[Interval], pd.Series | None],
    overrides: Mapping[str, str] | None,
    diagnostics: Diagnostics,
    *,
    enabled: bool = True,
    cross_rate: Callable[[str, Interval], pd.Series | None] | None = None,
) -> ToEur:
    """The conversion :meth:`SeriesFetcher.get_eur` applies to every series.

    The currency is the one the series was served in
    (:func:`~insidefolio.prices.fx.series_currency`); ``eurusd_rate`` is
    asked for the EUR/USD rate once per interval, and only when a dollar
    series needs it. A series in another currency is converted with
    ``cross_rate(currency, interval)``, the rate in units per euro, asked once
    per currency and interval (see :func:`~insidefolio.prices.fx.cross_to_eur`);
    without ``cross_rate`` it is left as it is, with a note (see
    :func:`~insidefolio.prices.fx.to_eur`).

    With ``strict`` the result is an amount in euro or ``None``: a series with
    no rate or no known currency is refused, and ``enabled`` (a choice about
    the returns) does not apply.
    """
    rates: dict[Interval, pd.Series | None] = {}
    crosses: dict[tuple[str, Interval], pd.Series | None] = {}
    seen: set[str] = set()

    def to_eur(found: PriceSeries, interval: Interval, *, strict: bool = False) -> pd.Series | None:
        currency = series_currency(found, overrides)
        convert = enabled or strict
        if strict and (currency is None or (cross_rate is None and currency not in ("EUR", "USD"))):
            return None
        if convert and cross_rate is not None and currency not in (None, "EUR", "USD"):
            assert currency is not None
            base = SUBUNITS.get(currency, (currency, 1.0))[0]
            key = (base, interval)
            if base != "EUR" and key not in crosses:
                crosses[key] = valid_rate(cross_rate(base, interval))
            rate = crosses.get(key)
            if strict and base != "EUR" and rate is None:
                return None
            return cross_to_eur(
                found.series.copy(),
                found.resolved_symbol or found.symbol,
                currency,
                rate,
                diagnostics,
                seen,
            )
        fx = None
        if convert and currency == "USD":
            if interval not in rates:
                rates[interval] = valid_rate(eurusd_rate(interval))
            fx = rates[interval]
            if strict and fx is None:
                return None
        result = fx_to_eur(
            found.series.copy(),
            found.resolved_symbol or found.symbol,
            fx,
            overrides,
            diagnostics,
            convert,
            seen,
            currency=currency,
        )
        assert result is not None  # to_eur never returns None for a non-None input
        return result

    return to_eur


def _yahoo_rate(yahoo: YahooProvider, currency: str, interval: Interval) -> pd.Series | None:
    """Yahoo's ``EUR<currency>=X`` (units of ``currency`` per euro), as served."""
    found = yahoo.fetch(yahoo_rate_symbol(currency), "max", interval)
    return None if found is None or len(found.series) == 0 else found.series


def _eur_per_unit(fetcher: SeriesFetcher, currency: str, as_of: date) -> float | None:
    """What one unit of ``currency`` is worth in euro on ``as_of``; ``None``
    without a rate."""
    if currency == "EUR":
        return 1.0
    if fetcher.to_eur is None:
        return None
    one = pd.Series([1.0], index=pd.DatetimeIndex([pd.Timestamp(as_of)]))
    found = PriceSeries(one, symbol=currency, source="yahoo", currency=currency)
    converted = fetcher.to_eur(found, "1d", strict=True)
    if converted is None or len(converted) == 0 or not _is_price(float(converted.iloc[-1])):
        return None
    return float(converted.iloc[-1])


def _gains(
    portfolio: Portfolio,
    isin_by_ticker: Mapping[str, str],
    fetcher: SeriesFetcher,
    as_of: date,
    diagnostics: Diagnostics,
) -> dict[str, float]:
    """The gain per euro of each fund and stock, ticker-keyed. The average cost
    of a line in another currency is converted at the rate of ``as_of``, as the
    file does not say when it was bought; without a rate its gain is not known
    and counts as zero, with a warning."""
    rates = {c: _eur_per_unit(fetcher, c, as_of) for c in {p.currency for p in portfolio.funds}}
    for p in portfolio.funds:
        if p.average_cost and rates[p.currency] is None:
            diagnostics.warn(
                "cost_not_converted",
                f"{p.name} ({p.isin}): its average cost is in {p.currency} and there is no"
                " exchange rate to convert it to euro, so the tax on selling it is counted as"
                " zero",
                isin=p.isin,
                name=p.name,
                currency=p.currency,
            )
    return position_gains(portfolio, isin_by_ticker, rates)


def _nominal_rates(
    portfolio: Portfolio,
    config: AppConfig,
    by_hand: Collection[str],
    fetcher: SeriesFetcher,
    as_of: date,
) -> dict[str, float | None]:
    """What one unit of its nominal is worth in euro, for each bond in another
    currency described under ``bonds:``. The nominal of an inferred bond comes
    from its value, so it is in euro already."""
    lines = {p.isin: p.currency for p in portfolio.bonds}
    out: dict[str, float | None] = {}
    for bond in config.bonds:
        if bond.isin not in by_hand or bond.isin not in lines:
            continue
        currency = bond.currency if bond.currency != "EUR" else lines[bond.isin]
        if currency != "EUR":
            out[bond.isin] = _eur_per_unit(fetcher, currency, as_of)
    return out


def _unshrunk(config: AppConfig, cash_like: Iterable[str]) -> frozenset[str]:
    """The money-market funds the covariance leaves out of its shrinkage."""
    return frozenset() if config.model.money_market_shrinkage else frozenset(cash_like)


def _money_market_yields(
    config: AppConfig,
    fetcher: SeriesFetcher,
    cash_like: set[str],
    diagnostics: Diagnostics,
) -> dict[str, float]:
    """Measured yield of each money-market fund: one value shared by
    mean-variance, the frontier and the Monte Carlo."""
    model = config.model
    out: dict[str, float] = {}
    for ticker in sorted(cash_like):
        series = fetcher.get(ticker, period="1y", interval="1d")
        result = money_market_yield(series, model.money_market_window_days, model.risk_free_rate)
        out[ticker] = result.value
        emit = diagnostics.info if result.measured else diagnostics.warn
        emit(
            "money_market_yield" if result.measured else "money_market_yield_fallback",
            f"{ticker}: money-market yield {result.value:.2%}/year, {result.source}",
            ticker=ticker,
        )
    return out


@dataclass(frozen=True)
class _Quote:
    """The last market price of a fund."""

    eur: float | None
    """In euro; ``None`` when it cannot be converted."""
    currency: str | None
    """The currency it is quoted in; ``None`` when not known."""


def _last_price_in_eur(
    fetcher: SeriesFetcher, ticker: str, overrides: Mapping[str, str] | None
) -> _Quote | None:
    """The last close of ``ticker`` and its value in euro; ``None`` without a price.

    The value is that of :func:`_last_close`, so a typed position is worth what
    the models will read; the currency is the one the close was served in (see
    :func:`~insidefolio.prices.fx.series_currency`), to say which rate is
    missing.
    """
    found = fetcher.fetch(ticker, "max", "1d")
    if found is None or len(found.series) == 0:
        found = fetcher.fetch(ticker, "5d", "1d")
    if found is None or len(found.series) == 0 or not _is_price(found.series.iloc[-1]):
        return None
    return _Quote(_last_close(fetcher, ticker), series_currency(found, overrides))


def _last_close(fetcher: SeriesFetcher, ticker: str) -> float | None:
    """The last close of ``ticker``, in euro; ``None`` without a price or
    without the rate to convert it: a price in another currency is no value,
    and neither is one that is not a finite number above zero."""
    if not ticker:
        return None
    series = fetcher.get_eur(ticker, "max", "1d", strict=True)
    if series is None or len(series) == 0:
        series = fetcher.get_eur(ticker, "5d", "1d", strict=True)
    if series is None or len(series) == 0:
        return None
    last = float(series.iloc[-1])
    return last if _is_price(last) else None


def _is_price(value: float) -> bool:
    return isfinite(value) and value > 0


def _warn_not_converted(
    fetcher: SeriesFetcher,
    portfolio: Portfolio,
    last_prices: Mapping[str, float | None],
    ticker_by_isin: Mapping[str, str],
    overrides: Mapping[str, str] | None,
    diagnostics: Diagnostics,
) -> None:
    """A warning for each position with a market price that is not in euro and
    cannot be converted: it keeps the value it had."""
    for p in portfolio.funds:
        ticker = ticker_by_isin[p.isin]
        found = None if last_prices.get(p.isin) is not None else fetcher.fetch(ticker, "max", "1d")
        if found is None or len(found.series) == 0 or not _is_price(found.series.iloc[-1]):
            continue
        currency = series_currency(found, overrides) or "unknown"
        diagnostics.warn(
            "market_price_not_converted",
            f"{p.name} ({ticker}): its market price is in {currency} and cannot be converted to"
            f" euro, so the position keeps its value of EUR {p.value:,.2f}, not updated to"
            " the market.",
            isin=p.isin,
            name=p.name,
            ticker=ticker,
            currency=currency,
            value=f"{p.value:,.2f}",
        )


#: Below this yield (the low end of the usual YTM bracket) the bond is days
#: from maturity and its price, not its yield, sets the number: the duration
#: is discounted at the risk-free rate instead.
_DURATION_MIN_YIELD = -0.5


def _reconcile_bonds(
    config: AppConfig,
    bond_vals: dict[str, float],
    as_of: date,
    default_vol: float,
    risk_free_rate: float,
    diagnostics: Diagnostics,
    nominal_rates: Mapping[str, float | None] | None = None,
) -> list[ReconciledBond]:
    """The bonds held, with their yield and duration. These compare the value
    with the nominal, so they are worked out in the currency of the nominal:
    ``nominal_rates`` has its worth in euro (``None``: not known) for the bonds
    where it is not the euro."""
    out: list[ReconciledBond] = []
    settled = settlement_date(as_of)  # MOT prices settle T+2 (TARGET calendar)
    for bond_cfg in config.bonds:
        value = bond_vals.get(bond_cfg.isin)
        if value is None:
            continue
        rate = (nominal_rates or {}).get(bond_cfg.isin, 1.0)
        paid = value if rate is None else value / rate
        ytm: float | None
        try:
            if rate is None:
                raise ValueError(f"no exchange rate for the nominal of {bond_cfg.isin}")
            ytm = yield_to_maturity(bond_cfg, paid, settled)
        except ValueError:
            ytm = None
            diagnostics.warn(
                "bond_ytm_unavailable",
                f"{bond_cfg.name} ({bond_cfg.isin}): no yield to maturity matches its value of "
                f"EUR {value:,.2f}, so it is counted at the risk-free rate "
                f"({risk_free_rate:.2%}).",
                isin=bond_cfg.isin,
                name=bond_cfg.name,
                value=f"{value:,.2f}",
                rate=f"{risk_free_rate:.2%}",
            )
        duration = bond_cfg.duration
        if duration is None:
            usable = ytm is not None and ytm > _DURATION_MIN_YIELD
            duration = modified_duration(
                bond_cfg, paid, settled, rate=ytm if usable else risk_free_rate
            )
        vol = bond_cfg.annual_vol if bond_cfg.annual_vol is not None else default_vol
        out.append(
            ReconciledBond(
                isin=bond_cfg.isin,
                config=bond_cfg,
                market_value=value,
                ytm=ytm,
                modified_duration=duration,
                vol=vol,
                years_to_maturity=years_to_maturity(bond_cfg, settled),
            )
        )
    return out


def _resolve_views(
    config: AppConfig, ticker_by_isin: Mapping[str, str], diagnostics: Diagnostics
) -> list[ResolvedView]:
    """The views on the positions analysed (``ticker_by_isin``); one on
    anything else has no return to move and is dropped, with a warning."""
    views: list[ResolvedView] = []
    for v in config.views:
        asset = _ticker_for_key(config, v.asset, ticker_by_isin, diagnostics)
        if asset is None:
            _view_not_held(v.asset, diagnostics)
            continue
        if v.benchmark is None:
            views.append(
                ResolvedView(
                    assets=(asset,), expected_return=v.expected_return, confidence=v.confidence
                )
            )
            continue
        benchmark = _ticker_for_key(config, v.benchmark, ticker_by_isin, diagnostics)
        if benchmark is None:
            _view_not_held(v.benchmark, diagnostics)
            continue
        if benchmark == asset:
            # Long and short on one fund would read as a negative absolute view.
            diagnostics.warn(
                "bl_view_same_benchmark",
                f"View on {v.asset} ignored: its benchmark {v.benchmark} is the same fund",
                asset=v.asset,
                benchmark=v.benchmark,
            )
            continue
        views.append(
            ResolvedView(
                assets=(asset, benchmark),
                expected_return=v.expected_return,
                confidence=v.confidence,
            )
        )
    return views


def _view_not_held(key: str, diagnostics: Diagnostics) -> None:
    if _said_ambiguous(key, diagnostics):
        return
    diagnostics.warn(
        "bl_view_not_held",
        f"Black-Litterman view ignored: {key} is not among the positions analysed",
        asset=key,
    )


def _ticker_for_key(
    config: AppConfig, key: str, ticker_by_isin: Mapping[str, str], diagnostics: Diagnostics
) -> str | None:
    """The ticker of the position analysed (``ticker_by_isin``) that ``key``, an
    ISIN or a ticker with or without its suffix, stands for; ``None`` when there
    is none, or more than one, which is said.

    ``config`` has the entries of what is not analysed too: a key that names
    one of those does not pass to a position that resembles it.
    """
    found = sorted({ticker_by_isin[i] for i in config.isins_of(key) if i in ticker_by_isin})
    if len(found) > 1 and not _said_ambiguous(key, diagnostics):
        candidates = ", ".join(found)
        diagnostics.warn(
            "ticker_ambiguous",
            f"{key} could mean more than one position ({candidates}), so the views, the benchmark"
            " and the scenarios that use it are not applied. Write the whole ticker or the ISIN.",
            key=key,
            candidates=candidates,
        )
    return found[0] if len(found) == 1 else None


def _said_ambiguous(key: str | None, diagnostics: Diagnostics) -> bool:
    return any(d.code == "ticker_ambiguous" and d.context["key"] == key for d in diagnostics)


def _weekly_log_returns(series: pd.Series | None, min_weeks: int = 2) -> pd.Series | None:
    if series is None or len(series) < min_weeks:
        return None
    r = cast(pd.Series, np.log(series / series.shift(1))).dropna()
    if len(r) == 0:
        return None
    r.index = pd.to_datetime(r.index).to_period("W")
    grouped: pd.Series = r.groupby(level=0).sum()
    return grouped


def _run_factors(
    config: AppConfig,
    fetcher: SeriesFetcher,
    tickers: Sequence[str],
    isin_by_ticker: dict[str, str],
    values: dict[str, float],
    cash_like: set[str],
    diagnostics: Diagnostics | None = None,
) -> dict[str, float]:
    """Factor betas (legacy ``run_factor_exposure``).

    Funds, factors and market are all read in euro. The legacy script read
    them as quoted, so a euro fund was regressed on a dollar market and the
    exchange rate pulled its market beta down.
    """
    factors_cfg = config.model.factors
    asset_returns: dict[str, pd.Series] = {}
    for t in tickers:
        r = _weekly_log_returns(fetcher.get_eur(t, "3y", "1wk"), min_weeks=52)
        if r is None:
            proxy = config.instruments[isin_by_ticker[t]].proxy
            if proxy:
                r = _weekly_log_returns(fetcher.get_eur(proxy, "3y", "1wk"), min_weeks=52)
        if r is not None:
            asset_returns[t] = r
    factor_returns = {
        name: series
        for name, proxy in factors_cfg.proxies.items()
        if (series := _weekly_log_returns(fetcher.get_eur(proxy, "3y", "1wk"))) is not None
    }
    market_returns = _weekly_log_returns(fetcher.get_eur(factors_cfg.market_proxy, "3y", "1wk"))
    if market_returns is None:
        return {}
    return factor_betas(
        asset_returns, factor_returns, market_returns, values, cash_like, diagnostics
    )


def _stress_candidates(
    ticker: str,
    fetcher: SeriesFetcher,
    proxy: str | None,
    fallback: str | None,
) -> list[tuple[str, pd.Series | None]]:
    candidates: list[tuple[str, pd.Series | None]] = [
        ("direct", fetcher.get_eur(ticker, "max", "1d"))
    ]
    for name in (proxy, fallback):
        if name:
            candidates.append((f"proxy:{name}", fetcher.get_eur(name, "max", "1d")))
    return candidates


def _beta_series(
    fetcher: SeriesFetcher,
    market_proxy: str,
    tickers: Sequence[str],
    proxies: Mapping[str, str | None],
    fallbacks: Mapping[str, str | None],
) -> tuple[pd.Series | None, dict[str, pd.Series | None], dict[str, pd.Series | None]]:
    """``(market, proxy_series, fallback_series)`` for the stress betas: 5
    years of weekly closes, all in euro. A euro fund regressed on a dollar
    market would read the exchange rate as a lower beta."""
    market = fetcher.get_eur(market_proxy, period="5y", interval="1wk")
    proxy_series = {
        t: fetcher.get_eur(proxies.get(t) or t, period="5y", interval="1wk") for t in tickers
    }
    fallback_series: dict[str, pd.Series | None] = {}
    for t in tickers:
        fallback_name = fallbacks.get(t)
        if fallback_name:
            fallback_series[t] = fetcher.get_eur(fallback_name, period="5y", interval="1wk")
    return market, proxy_series, fallback_series


def _run_stress(
    config: AppConfig,
    fetcher: SeriesFetcher,
    tickers: Sequence[str],
    proxies: dict[str, str | None],
    fallbacks: dict[str, str | None],
    values: dict[str, float],
    bond_vals: dict[str, float],
    bonds: list[ReconciledBond],
    cash_like: set[str],
    diagnostics: Diagnostics,
    total_value: float,
    ticker_for_key: Callable[[str], str | None],
) -> StressSection:
    stress_cfg = config.model.stress
    # the extra shocks may name a position by ISIN or bare ticker
    parametric_scenarios = [
        s.model_copy(update={"extra": {ticker_for_key(k) or k: v for k, v in s.extra.items()}})
        for s in stress_cfg.parametric
    ]
    candidates = {
        t: _stress_candidates(t, fetcher, proxies.get(t), fallbacks.get(t))
        for t in tickers
        if t not in cash_like
    }
    replay = historical_replay(tickers, candidates, stress_cfg.historical, cash_like)
    uncovered = uncovered_weights(replay, values)

    market_series, proxy_series, fallback_series = _beta_series(
        fetcher, stress_cfg.market_proxy, tickers, proxies, fallbacks
    )
    beta_fallback = {c.ticker: c.beta_fallback for c in config.instruments.values() if c.ticker}
    betas = estimate_betas(
        tickers, market_series, proxy_series, fallback_series, beta_fallback, cash_like, diagnostics
    )

    factor_sensitivities: dict[str, FactorSensitivities] = {}
    for scenario in parametric_scenarios:
        if scenario.factor is None:
            continue
        factor_sensitivities[scenario.name] = estimate_factor_sensitivities(
            tickers,
            market_series,
            fetcher.get_eur(scenario.factor.ticker, period="5y", interval="1wk"),
            proxy_series,
            fallback_series,
            cash_like,
            scenario.factor.ticker,
            diagnostics,
        )

    bond_durations = {b.isin: b.modified_duration for b in bonds}
    bond_names = {b.isin: b.config.name for b in bonds}
    historical = run_historical(
        stress_cfg.historical,
        replay,
        values,
        bond_vals,
        bond_durations,
        bond_names,
        total_value,
        stress_cfg.min_coverage,
    )
    parametric = run_parametric(
        parametric_scenarios,
        betas,
        values,
        bond_vals,
        bond_durations,
        bond_names,
        total_value,
        factor_sensitivities,
    )
    return StressSection(
        replay=replay,
        uncovered=uncovered,
        betas=betas,
        historical=historical,
        parametric=parametric,
        factor_sensitivities=factor_sensitivities,
    )


def _fixed_income_rates(
    bonds: Sequence[ReconciledBond], horizon_years: int, steps_per_year: int, risk_free_rate: float
) -> np.ndarray:
    """The annual rate of the fixed-income sleeve in each Monte Carlo step:
    every bond's yield to maturity until it is repaid, then the risk-free
    rate, weighted by today's values. With every bond maturing after the
    horizon this is the value-weighted yield in every step."""
    n = horizon_years * steps_per_year
    rates = np.zeros(n)
    total = sum(b.market_value for b in bonds)
    if total <= 0:
        return rates
    dt = 1 / steps_per_year
    for b in bonds:
        weight = b.market_value / total
        rates += weight * np.array(
            [
                rate_between(b.ytm, b.years_to_maturity, t * dt, (t + 1) * dt, risk_free_rate)
                for t in range(n)
            ]
        )
    return rates


def _run_montecarlo(
    config: AppConfig,
    fetcher: SeriesFetcher,
    tickers: Sequence[str],
    proxies: dict[str, str | None],
    fallbacks: dict[str, str | None],
    values: dict[str, float],
    bond_vals: dict[str, float],
    bonds: list[ReconciledBond],
    equity_value: float,
    total_value: float,
    cash_yields: dict[str, float],
    as_of: date,
    diagnostics: Diagnostics,
) -> MonteCarloSection | None:
    """The simulations; ``None``, with a warning, when the prices cover fewer
    than two complete months, or the positions share fewer than two."""
    mc = config.model.monte_carlo

    def fetch_monthly(ticker: str, period: Period, interval: Interval) -> pd.Series | None:
        del interval
        monthly = fetcher.get_eur(ticker, period=period, interval="1mo")
        if monthly is not None and len(monthly):
            return monthly
        # that request failed: the daily prices, already here, hold the same months
        return cut_and_resample(fetcher.get_eur(ticker, "max", "1d"), period, "1mo")

    panel, _sources = build_extended_panel(
        list(tickers),
        fetch_monthly,
        proxies,
        fallbacks,
        interval="1mo",
        min_months_direct=config.model.min_months_direct,
        use_extension=config.model.proxy_extension,
        diagnostics=diagnostics,
    )
    try:
        if panel is None or not set(tickers) <= set(panel.columns):
            raise NotEnoughHistoryError("no monthly prices")
        params = estimate_parameters(
            panel[list(tickers)],
            values,
            cash_like_yields=cash_yields,
            min_months=mc.min_months,
            mu_cap=mc.mu_cap,
            mu_floor=mc.mu_floor,
            mu_default=mc.mu_default,
            mu_discount=mc.mu_discount,
            as_of=as_of,
        )
    except NoCommonHistoryError as exc:
        diagnostics.warn(
            "mc_no_common_months",
            f"Monte Carlo simulations not run: {exc}, too few to estimate how they move together.",
            tickers=exc.tickers,
            months=exc.months,
        )
        return None
    except NotEnoughHistoryError:
        diagnostics.warn(
            "monte_carlo_skipped",
            "Monte Carlo simulations not run: the prices cover fewer than two complete months.",
        )
        return None
    fixed_income_value = sum(bond_vals.values())
    fi_return = _fixed_income_rates(
        bonds, mc.horizon_years, mc.steps_per_year, config.model.risk_free_rate
    )
    _fi_total, _fi_ytm, fi_vol = aggregate_fixed_income(
        [FixedIncomePosition(b.market_value, 0.0, b.vol) for b in bonds]
    )

    common = {
        "horizon_years": mc.horizon_years,
        "steps_per_year": mc.steps_per_year,
    }
    traj_gbm = simulate_gbm(
        equity_value,
        fixed_income_value,
        params.mu_portfolio,
        params.sigma_portfolio,
        fi_return,
        fi_vol,
        mc.contribution,
        n_simulations=mc.n_simulations,
        seed=mc.seed,
        **common,
    )
    candidates = [fetcher.get_eur(name, "max", "1mo") for name in mc.market_history_proxies]
    market_rets = market_history(candidates, as_of=as_of)
    trajectories = {"gbm": traj_gbm}
    if market_rets is None and mc.steps_per_year != 12:
        # the portfolio's own returns are monthly: one per step would be too many or too few
        diagnostics.warn(
            "mc_bootstrap_not_monthly",
            "Block bootstrap not run: no market index has a long enough history, and the"
            f" portfolio's own returns are monthly, not for {mc.steps_per_year} steps a year.",
            steps=mc.steps_per_year,
        )
    else:
        try:
            trajectories["bootstrap"] = simulate_bootstrap(
                equity_value,
                fixed_income_value,
                params.portfolio_returns,
                fi_return,
                fi_vol,
                mc.contribution,
                params.mu_portfolio,
                params.sigma_portfolio,
                market_rets,
                n_simulations=mc.n_simulations,
                block=mc.block,
                seed=mc.seed + 1,
                **common,
            )
            if market_rets is None:
                diagnostics.warn(
                    "mc_bootstrap_portfolio_history",
                    "No long market proxy: the bootstrap uses the portfolio's own common history.",
                )
        except NotEnoughHistoryError:
            diagnostics.warn(
                "mc_bootstrap_skipped",
                f"Block bootstrap not run: it draws blocks of {mc.block} months, and neither the"
                " portfolio nor a market index has enough of them.",
                block=mc.block,
            )
    trajectories["multivariate"] = simulate_multivariate(
        equity_value,
        fixed_income_value,
        params,
        fi_return,
        fi_vol,
        mc.contribution,
        mc.rebalancing,
        n_simulations=mc.n_simulations_multivariate,
        seed=mc.seed + 2,
        **common,
    )
    n_steps = mc.horizon_years * mc.steps_per_year
    invested_capital = total_value + mc.contribution * n_steps
    # The total-minus-positions difference (accrued, CSV rounding) is kept
    # constant in every path, not treated as spendable cash (v4.10).
    residual = total_value - equity_value - fixed_income_value
    trajectories = {method: paths + residual for method, paths in trajectories.items()}
    summaries = {
        method: summarise(
            traj,
            total_value,
            invested_capital,
            horizon_years=mc.horizon_years,
            contribution=mc.contribution,
            steps_per_year=mc.steps_per_year,
        )
        for method, traj in trajectories.items()
    }
    return MonteCarloSection(
        parameters=params,
        invested_capital=invested_capital,
        trajectories=trajectories,
        summaries=summaries,
    )


def _scenario_by_ticker(
    scenario: FrontierScenario, ticker_for_key: Callable[[str], str | None]
) -> FrontierScenario:
    """Re-key a hand-written scenario (ISIN, ticker or bare ticker) by ticker;
    keys of nothing analysed are kept as they are so that the scenario is skipped."""

    def key(k: str) -> str:
        return ticker_for_key(k) or k

    return FrontierScenario(
        name=scenario.name,
        sell={key(k): v for k, v in scenario.sell.items()},
        buy={key(k): v for k, v in scenario.buy.items()},
        new_money=scenario.new_money,
    )


def _run_tax_aware_mv(
    config: AppConfig,
    gains: Mapping[str, float],
    weekly_10y: pd.DataFrame,
    freq_10y: int,
    bounds: dict[str, tuple[float, float]],
    values: dict[str, float],
    tickers: Sequence[str],
    isin_by_ticker: dict[str, str],
    cash_yields: dict[str, float],
    diagnostics: Diagnostics,
) -> TaxAwareSection | None:
    model = config.model
    rates = tax_rates(config, {t: isin_by_ticker[t] for t in tickers})
    total = sum(values[t] for t in tickers)
    w0 = {t: values[t] / total for t in tickers}
    horizon = model.mv_cost_horizon_years
    cost = {t: rates[t] * gains[t] / horizon for t in tickers}
    try:
        result = mean_variance.optimise_net_of_tax(
            weekly_10y,
            bounds,
            freq_10y,
            current_weights=w0,
            tax_cost=cost,
            risk_aversion=model.black_litterman.delta,
            risk_free_rate=model.risk_free_rate,
            long_term_return=model.long_term_return,
            shrink_historical=model.mu_shrink_historical,
            shrink_anchor=model.mu_shrink_anchor,
            mu_floor=model.mu_floor,
            mu_cap=model.mu_cap,
            mu_discount=model.mu_discount,
            cash_like_yields=cash_yields,
            unshrunk=_unshrunk(config, cash_yields),
        )
    except Exception as exc:  # the legacy reports and carries on
        diagnostics.warn(
            "mv_net_of_tax_failed",
            f"Mean-variance net of tax not computed: {type(exc).__name__}: {exc}",
            exception=str(exc),
        )
        return None
    tax_due = sum(
        sale_tax(max(0.0, (w0[t] - result.weights[t]) * total), gains[t], rates[t]) for t in tickers
    )
    turnover = sum(abs(result.weights[t] - w0[t]) for t in tickers) / 2
    return TaxAwareSection(
        result=result,
        current_weights=w0,
        gain_per_euro=dict(gains),
        tax_rate=rates,
        tax_due=tax_due,
        turnover=turnover,
    )


def _run_frontier(
    config: AppConfig,
    gains: Mapping[str, float],
    weekly_10y: pd.DataFrame,
    freq_10y: int,
    bounds: dict[str, tuple[float, float]],
    values: dict[str, float],
    tickers: Sequence[str],
    isin_by_ticker: dict[str, str],
    cash_yields: dict[str, float],
    ticker_for_key: Callable[[str], str | None],
    diagnostics: Diagnostics,
) -> FrontierSection:
    model = config.model
    mu, cov = frontier.parameters(
        weekly_10y,
        freq_10y,
        long_term_return=model.long_term_return,
        shrink_historical=model.mu_shrink_historical,
        shrink_anchor=model.mu_shrink_anchor,
        floor=model.mu_floor,
        cap=model.mu_cap,
        discount=model.mu_discount,
        cash_like_yields=cash_yields,
        unshrunk=_unshrunk(config, cash_yields),
    )
    total = sum(values[t] for t in tickers)
    current_weights = np.array([values[t] / total for t in tickers])
    current = frontier.portfolio_metrics(current_weights, mu, cov, model.risk_free_rate)
    bounds_list = [bounds[t] for t in tickers]
    points = frontier.optimal_points(mu, cov, bounds_list, model.risk_free_rate)

    rates = tax_rates(config, {t: isin_by_ticker[t] for t in tickers})
    core = [t for k in config.scenarios.core if (t := ticker_for_key(k)) is not None]
    cash_like_tickers = {t for t in tickers if config.instruments[isin_by_ticker[t]].cash_like}
    scenarios = frontier.generate_scenarios(values, core, cash_like_tickers)
    scenarios += [_scenario_by_ticker(sc, ticker_for_key) for sc in config.scenarios.frontier]

    scenario_results: list[ScenarioResult] = []
    for scenario in scenarios:
        # not a key of nothing held, whose sale is ignored: the whole scenario is unclear
        if unclear := [
            k for k in (*scenario.sell, *scenario.buy) if _said_ambiguous(k, diagnostics)
        ]:
            info = f"ambiguous tickers: {', '.join(sorted(set(unclear)))}"
            scenario_results.append(ScenarioResult(scenario.name, None, info))
            continue
        new_values, info = frontier.apply_scenario(scenario, values)
        if new_values is None:
            scenario_results.append(ScenarioResult(scenario.name, None, info))
            continue
        new_total = sum(new_values[t] for t in tickers)
        w = np.array([new_values[t] / new_total for t in tickers])
        metrics = frontier.portfolio_metrics(w, mu, cov, model.risk_free_rate)
        tax = sum(
            sale_tax(values[t] - new_values[t], gains[t], rates[t])
            for t in tickers
            if new_values[t] < values[t] - 0.01
        )
        out_of_bounds = frontier.bound_violations(tickers, w, bounds)
        scenario_results.append(
            ScenarioResult(
                scenario.name,
                metrics,
                info,
                tax=tax,
                out_of_bounds=tuple(out_of_bounds),
                delta_sharpe=metrics[2] - current[2],
            )
        )
    diagnostics.info(
        "frontier_scenarios_gross",
        "Scenario Sharpe ratios are gross of tax; out-of-bounds scenarios are free"
        " comparisons, excluded from the constrained optimum.",
    )

    return FrontierSection(
        mu=mu, cov=cov, current=current, points=points, scenarios=scenario_results
    )
