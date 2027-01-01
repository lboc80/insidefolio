# <picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/lboc80/insidefolio/master/logo/logo-3d-slogan-dark.png"><img src="https://raw.githubusercontent.com/lboc80/insidefolio/master/logo/logo-3d-slogan-light.png" alt="Insidefolio: your portfolio, unpacked." width="420"></picture>

[![CI](https://github.com/lboc80/insidefolio/actions/workflows/ci.yml/badge.svg)](https://github.com/lboc80/insidefolio/actions/workflows/ci.yml)
[![Coverage](https://codecov.io/gh/lboc80/insidefolio/graph/badge.svg)](https://codecov.io/gh/lboc80/insidefolio)
[![PyPI](https://img.shields.io/pypi/v/insidefolio)](https://pypi.org/project/insidefolio/)
[![Python](https://img.shields.io/pypi/pyversions/insidefolio)](https://pypi.org/project/insidefolio/)
[![Docker Hub](https://img.shields.io/docker/v/lboc80/insidefolio?sort=semver&label=docker)](https://hub.docker.com/r/lboc80/insidefolio)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue)](https://github.com/lboc80/insidefolio/blob/master/LICENSE)

Broker-agnostic portfolio analysis. Give it your positions as a CSV, JSON or
YAML file, or type them into a local web page, and it writes a report that shows
what your ETFs, stocks and bonds hold together, how much risk they carry and how
they could be balanced.

It runs on your computer. The quantities, costs and values of your positions are
never sent anywhere; the ISINs and tickers are, to look up prices and holdings
([details](#data-sources-and-privacy)).

> Not financial advice, see [DISCLAIMER.md](https://github.com/lboc80/insidefolio/blob/master/DISCLAIMER.md). The numbers are
> statistical estimates on historical data and on your own assumptions.

[Quick start](#quick-start) ·
[What it can analyse](#what-it-can-analyse) ·
[Portfolio file](#portfolio-file) ·
[Command line](#command-line) ·
[Privacy](#data-sources-and-privacy) ·
[Documentation](#documentation)

## What it looks like

Five pages of the
[example report](https://github.com/lboc80/insidefolio/blob/master/examples/example_report.pdf)
(PDF, 39 pages). The portfolio is invented and the data is simulated: the funds
and companies exist, but their prices, returns and holdings here are not the
real ones.

| | | |
|---|---|---|
| ![Cover](https://raw.githubusercontent.com/lboc80/insidefolio/master/examples/report-cover.png) | ![Allocation](https://raw.githubusercontent.com/lboc80/insidefolio/master/examples/report-allocation.png) | ![Risk](https://raw.githubusercontent.com/lboc80/insidefolio/master/examples/report-risk.png) |
| ![Efficient frontier](https://raw.githubusercontent.com/lboc80/insidefolio/master/examples/report-frontier.png) | ![Conclusions](https://raw.githubusercontent.com/lboc80/insidefolio/master/examples/report-conclusions.png) | |

## Features

| | In the report |
|---|---|
| **Allocation** | Mean-variance and Black-Litterman optimal weights, blended with the bonds (yield, duration), also net of an approximate capital-gains tax. Your own views, if you [write them](https://github.com/lboc80/insidefolio/blob/master/docs/CONFIGURATION.md#views). |
| **Efficient frontier** | The frontier with the capital market line and, if you [write them](https://github.com/lboc80/insidefolio/blob/master/docs/CONFIGURATION.md#what-if-scenarios), what-if scenarios. |
| **Risk** | Contribution of each position to volatility, drawdowns, rolling windows. |
| **Stress tests** | Replays of 2008, Covid 2020 and 2022 and, if you [write them](https://github.com/lboc80/insidefolio/blob/master/docs/CONFIGURATION.md#hypothetical-stress-scenarios), hypothetical scenarios. |
| **Monte Carlo** | Geometric Brownian motion, block bootstrap and multivariate projections, tail risk. |
| **Exposure** | Currencies and factor betas. |
| **Look-through** | What the equity ETFs actually hold (companies, countries, sectors), concentration, and how much your funds overlap. |
| **Conclusions** | A rule-based reading of all the numbers: strengths, issues, notes. |

The report is a PDF, in English or Italian. The command line also writes
Markdown, JSON and CSV.

## Quick start

### Pull the image from Docker Hub

```bash
docker pull lboc80/insidefolio
```

Start the web page, then open <http://localhost:8080> and upload your
[portfolio file](#portfolio-file), or type the positions:

```bash
docker run --rm -p 127.0.0.1:8080:8080 lboc80/insidefolio web --host 0.0.0.0
```

Or try the command line on the bundled example, a synthetic portfolio (it
downloads real prices and holdings). The PDF report goes to `out/`:

```bash
mkdir -p out
docker run --rm -v "$PWD/out:/out" lboc80/insidefolio analyze examples/example_portfolio.csv \
  --config examples/config.example.yaml --out /out
```

For regular use, the recommended way is Docker Compose, which keeps the page
running: see [Docker](https://github.com/lboc80/insidefolio/blob/master/docs/USAGE.md#docker).

### Or install it locally

With Python 3.12 or later:

```bash
pip install "insidefolio[web]"
insidefolio web
```

Then open <http://localhost:8080>, as above. To try it first, download
[example_portfolio.csv](https://github.com/lboc80/insidefolio/blob/master/examples/example_portfolio.csv) and
[config.example.yaml](https://github.com/lboc80/insidefolio/blob/master/examples/config.example.yaml) and upload them.

To stop it: Ctrl+C. To work from the terminal instead, see
[Command line](#command-line). The optional extras are in
[USAGE.md](https://github.com/lboc80/insidefolio/blob/master/docs/USAGE.md#python-package).

### Your first report

Write your positions in a [portfolio file](#portfolio-file), see what the tool
makes of them, then run the analysis:

```bash
insidefolio analyze my_portfolio.csv --check
insidefolio analyze my_portfolio.csv
```

The first command shows the tickers it found and the lines it could not identify.
The second prints a summary and writes `portfolio-analysis_<date>.pdf` in the
current folder. With Docker, the same commands run in the container: see
[USAGE.md](https://github.com/lboc80/insidefolio/blob/master/docs/USAGE.md#docker).

## What it can analyse

It is built for **ETFs, single stocks and bonds**. Prices come from justETF and
Yahoo Finance, which cover what trades on an exchange.

| Instrument | Analysed | Limits |
|---|---|---|
| ETFs | Yes | Needs at least 30 daily prices, or a proxy index. Only equity funds are looked through, when their holdings are found. |
| Single stocks | Yes | For now, the same baseline expected return as an ETF. |
| Government and corporate bonds | Yes, by yield and duration | Rising coupons and premiums count only if you [describe them](https://github.com/lboc80/insidefolio/blob/master/docs/CONFIGURATION.md#terms-of-a-bond); inflation and currency risk are not modelled. Perpetual and some floating-rate bonds are left out. |
| Mutual funds | Mostly not | Their price history is usually not available. |
| Cash | Yes | In euro. |

- At least one fund or stock is needed: bonds and cash are analysed next to them.
- All results are in euro; prices in other currencies are converted.
- What cannot be analysed is left out, and the report names it with its value and
  weight.

The details for each instrument are in [PORTFOLIO.md](https://github.com/lboc80/insidefolio/blob/master/docs/PORTFOLIO.md#etfs).

## Portfolio file

One format, written as CSV, JSON or YAML. The export of a broker has to be
converted to it first. A position needs the ISIN, the quantity and the average
cost; the value is worked out from market prices or, for a bond, from that cost:

```yaml
extracted_at: '2026-12-21T10:30:00Z'    # when you read the positions, in UTC
cash: 2603.1                            # optional
positions:
  - isin: IE00B4L5Y983                  # a fund or a stock
    quantity: 520
    avg_cost: 84.1
  - isin: IT0005547408                  # a bond: its name, nominal and cost per 100
    instrument: BTP Valore Giu27
    quantity: 8000
    avg_cost: 100
```

The CSV has a line with the time, a header and one row per position, separated by
`;`. Start from the example in
[CSV](https://github.com/lboc80/insidefolio/blob/master/examples/example_portfolio.csv),
[JSON](https://github.com/lboc80/insidefolio/blob/master/examples/example_portfolio.json) or
[YAML](https://github.com/lboc80/insidefolio/blob/master/examples/example_portfolio.yaml); every
field is described in [PORTFOLIO.md](https://github.com/lboc80/insidefolio/blob/master/docs/PORTFOLIO.md).

## Command line

```bash
# choose the folder, the language and the format (pdf, md, both or none)
insidefolio analyze my_portfolio.csv --out reports --language it --format both

# only some sections, and the results as JSON
insidefolio analyze my_portfolio.csv --sections risk,stress --json result.json

# what the funds hold, company by company, as a CSV
insidefolio holdings my_portfolio.csv
```

All the options are in [USAGE.md](https://github.com/lboc80/insidefolio/blob/master/docs/USAGE.md#command-line).

## Configuration

Optional. Without it, the tool infers tickers, bounds, cash-like funds, bond terms
and currency exposure from the portfolio, and tells you what it inferred. A YAML
file changes any of it, and adds your views and scenarios:

```bash
insidefolio analyze my_portfolio.csv --config my_config.yaml
```

[CONFIGURATION.md](https://github.com/lboc80/insidefolio/blob/master/docs/CONFIGURATION.md) has
short examples, and
[config.example.yaml](https://github.com/lboc80/insidefolio/blob/master/examples/config.example.yaml)
every key with a comment.

## How it works

- Expected returns are shrunk towards a long-term anchor; covariance uses
  Ledoit-Wolf shrinkage on weekly returns.
- Bonds are kept outside the covariance and blended in by their yield and
  duration.
- The optimisers respect bounds on each position, and one risk-free rate is used
  across the whole analysis.
- Funds with a short history are extended with a long-history proxy index.
- Overlap between funds is measured company by company, as the smaller of the
  two amounts held, so that it can be read as euro in common.

The choices and their caveats are in
[METHOD.md](https://github.com/lboc80/insidefolio/blob/master/docs/METHOD.md).

## Pipeline architecture

The command line and the web page run the same function, `run_analysis`. It
prepares the data once, runs each analysis on it and collects everything in one
result, which the report is written from.

```mermaid
flowchart LR
    FILE[/"Portfolio file<br/>+ optional YAML"/]
    IMP["Import<br/>infer tickers, bonds,<br/>bounds"]
    PX["Prices<br/>in euro"]
    BOND["Fixed income<br/>yield, duration"]
    HOLD["Fund holdings"]
    PAN["Price panels<br/>10 years, full history"]

    subgraph AN["Analyses"]
        OPT["Optimisation<br/>mean-variance,<br/>Black-Litterman, frontier"]
        RISK["Risk<br/>volatility, drawdown"]
        SIM["Factors, stress,<br/>Monte Carlo"]
        EXP["Exposure<br/>currency, look-through"]
    end

    RES{{"PortfolioAnalysis"}}
    OUT[/"PDF, Markdown,<br/>JSON, CSV"/]

    FILE --> IMP
    IMP --> PX
    IMP --> BOND
    IMP --> HOLD
    PX --> PAN
    PAN --> OPT
    PAN --> RISK
    PX --> SIM
    BOND --> OPT
    BOND --> RISK
    BOND --> SIM
    HOLD --> EXP
    AN --> RES
    RES --> OUT
```

| Step | What happens | Code |
|---|---|---|
| Import | Reads the file and infers what the configuration does not say. | [`importers`](https://github.com/lboc80/insidefolio/tree/master/src/insidefolio/importers), [`instruments`](https://github.com/lboc80/insidefolio/tree/master/src/insidefolio/instruments), [`portfolio`](https://github.com/lboc80/insidefolio/tree/master/src/insidefolio/portfolio) |
| Prices and panels | Downloads and cleans the series, converts them to euro, and extends young funds with a proxy. The optimisers use the last 10 years, the risk figures the full common history. | [`prices`](https://github.com/lboc80/insidefolio/tree/master/src/insidefolio/prices) |
| Fixed income | Works out the yield and duration of each bond. | [`fixed_income`](https://github.com/lboc80/insidefolio/tree/master/src/insidefolio/fixed_income) |
| Optimisation | Estimates returns and covariance, then finds the optimal weights within the bounds. | [`models`](https://github.com/lboc80/insidefolio/tree/master/src/insidefolio/models) |
| Risk, factors, stress, Monte Carlo | Measures the current portfolio. Factors, stress and Monte Carlo read their own price series, not the panels. | [`risk`](https://github.com/lboc80/insidefolio/tree/master/src/insidefolio/risk) |
| Exposure | Opens the funds into companies, countries, sectors and currencies. | [`lookthrough`](https://github.com/lboc80/insidefolio/tree/master/src/insidefolio/lookthrough) |
| Report | Builds one document, then renders it as PDF or Markdown. | [`report`](https://github.com/lboc80/insidefolio/tree/master/src/insidefolio/report) |

No analysis uses the results of another. A position without enough price
history is left out before they start; when prices are too few for the
simulations or for a factor beta, the report says so and keeps the rest.

Inference, data sources, caches and the package layout are in
[ARCHITECTURE.md](https://github.com/lboc80/insidefolio/blob/master/docs/ARCHITECTURE.md).

## Data sources and privacy

Your portfolio file and configuration stay on your machine. To find prices and
holdings, the tool sends the **identifiers** of what you hold to third-party
services. Quantities, costs and values are never sent.

| Service | What it is asked for | What it receives |
|---|---|---|
| OpenFIGI | Ticker and type of each ISIN, bond terms | ISINs; for some Italian government bonds, the maturity month |
| Yahoo Finance (through `yfinance`) | Prices, exchange rates, country and sector of stocks | Tickers |
| justETF | ETF prices | ISINs |
| etfcompare.eu | Fund facts and holdings | ISINs |
| Borsa Italiana | Terms of listed bonds | ISINs |
| iShares, Xtrackers, SPDR | Holdings, when the configuration names them | The fund asked for |
| ECB | EUR/USD rate | Nothing about the portfolio |

Each service also sees your IP address and could tell which instruments were asked
for together. OpenFIGI, Borsa Italiana and the ECB can be turned off under
`sources:` in the configuration. Holdings can come from
[your own files](https://github.com/lboc80/insidefolio/blob/master/docs/USAGE.md#holdings-files-and-cache)
instead.

The tool does not ship any market data. These services have their own terms of
use, which may restrict automated access or reuse of the data. Check them before
you run the tool, keep the request rate polite (the tool spaces requests and
caches what it downloads), and do not redistribute the downloaded data.

The web page has no login: keep it on your computer. While it is running, it deletes
the uploaded file when the analysis ends and, by default, the report 30 minutes
later. What is left if you stop it earlier is in
[USAGE.md](https://github.com/lboc80/insidefolio/blob/master/docs/USAGE.md#uploads-and-reports).

## Documentation

| | |
|---|---|
| [USAGE.md](https://github.com/lboc80/insidefolio/blob/master/docs/USAGE.md) | Docker, Python package, command line, web page, cache |
| [PORTFOLIO.md](https://github.com/lboc80/insidefolio/blob/master/docs/PORTFOLIO.md) | The portfolio file, and what happens to each kind of instrument |
| [CONFIGURATION.md](https://github.com/lboc80/insidefolio/blob/master/docs/CONFIGURATION.md) | What is inferred and how to change it |
| [METHOD.md](https://github.com/lboc80/insidefolio/blob/master/docs/METHOD.md) | The calculations, the choices behind them and their limits |
| [ARCHITECTURE.md](https://github.com/lboc80/insidefolio/blob/master/docs/ARCHITECTURE.md) | Inference, data sources, caches and the package layout |

## Development and license

To work on the code, see [CONTRIBUTING.md](https://github.com/lboc80/insidefolio/blob/master/CONTRIBUTING.md).

GNU Affero General Public License v3, see [LICENSE](https://github.com/lboc80/insidefolio/blob/master/LICENSE).
