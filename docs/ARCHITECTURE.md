# Architecture

How the code is organised and how a run goes from a portfolio file to a report.
The reasons behind the calculations are in [METHOD.md](METHOD.md).

- [Entry points](#entry-points)
- [Pipeline](#pipeline)
- [Inference](#inference)
- [Sources and caches](#sources-and-caches)
- [Diagnostics](#diagnostics)
- [Report](#report)
- [Package layout](#package-layout)

## Entry points

The command line ([`cli.py`](../src/insidefolio/cli.py)) and the web page
([`web/app.py`](../src/insidefolio/web/app.py)) run the same function,
`run_analysis` in [`pipeline.py`](../src/insidefolio/pipeline.py). It prepares
the data once, runs each analysis on it and collects everything in one result, a
`PortfolioAnalysis`, which the report is written from.

The web server runs one analysis at a time, as they share the price sources, the
caches and matplotlib.

## Pipeline

The diagram of a run, and what each step does, are in the README under
[Pipeline architecture](../README.md#pipeline-architecture).

## Inference

`infer_configuration` reads the portfolio and completes the configuration with an
entry for every fund, stock and bond it does not describe
([`portfolio/infer.py`](../src/insidefolio/portfolio/infer.py)). From there on the
analysis only reads the completed configuration, so an inferred run and a fully
configured one follow the same path. `insidefolio analyze --check` stops here and
shows the result.

Nothing about a specific portfolio is in the code: tickers, ISINs, bounds,
proxies and scenarios come from the configuration or from the inference.

## Sources and caches

| Data | Source, in order |
|---|---|
| Tickers, type of instrument | configuration, OpenFIGI |
| Fund and stock prices | justETF (funds only), Yahoo Finance; the order is `sources.etf_price_sources` |
| Proxies, markets and factors | Yahoo Finance |
| EUR/USD | ECB, Yahoo Finance |
| Other exchange rates | Yahoo Finance |
| Bond terms | configuration, Borsa Italiana, OpenFIGI |
| Fund facts | etfcompare.eu |
| Fund holdings | your file in `holdings/`, then the configured sources (iShares, Xtrackers, SPDR, etfcompare.eu, static lists), else etfcompare.eu |
| Country and sector of a stock | Yahoo Finance |

A source that fails gives way to the next one. When none has the data, the report
says that it is missing; it is never guessed or redistributed.

Requests to the same host are spaced. Downloads other than prices are cached in
the `holdings` folder (see
[Holdings files and cache](USAGE.md#holdings-files-and-cache)); prices are kept
in memory for the run, and on disk only when `sources.price_cache_dir` is set.

## Diagnostics

Every choice and every problem met on the way (a ticker inferred, a position
left out, a price that could not be converted) is a diagnostic with a code, a
message and its data ([`diagnostics.py`](../src/insidefolio/diagnostics.py)). The
terminal prints the warnings, and the report shows the ones that change how its
figures should be read, translated by their code.

## Report

The report is built in two steps: `report/sections.py` turns the analysis into
a format-neutral document (`report/model.py`), and a renderer writes it as PDF
or Markdown. A new output format is a new renderer; a new section is a function
registered in `report/build.py`.

The conclusions come from fixed rules with configurable thresholds
(`report/rules.py`, `model.thresholds`), not from a language model. Labels are in
`report/locales/<language>.yaml`.

## Package layout

```
src/insidefolio/
  importers/     portfolio file (CSV, JSON, YAML) -> positions
  config/        configuration models, defaults, loading and checks
  portfolio/     inference, classification, weights, bounds, taxes
  instruments/   ISIN to ticker (OpenFIGI), bond terms (Borsa Italiana)
  prices/        price sources, history, proxies
  fixed_income/  bond cash flows, yield, duration
  models/        mean-variance, Black-Litterman, covariance, expected returns, frontier
  risk/          risk decomposition, drawdown, currency and factor exposure, stress, Monte Carlo
  lookthrough/   fund holdings, aggregation, overlap
  pipeline.py    runs everything and returns a PortfolioAnalysis
  report/        document model, sections, charts, rules, PDF and Markdown renderers
  cli.py         the command line
  web/           the local web page (FastAPI; the CSS is built from web/ at the root)
  testing/       offline fakes of every source, used by the tests
```
