# <picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/lboc80/insidefolio/master/logo/logo-3d-slogan-dark.png"><img src="https://raw.githubusercontent.com/lboc80/insidefolio/master/logo/logo-3d-slogan-light.png" alt="Insidefolio: your portfolio, unpacked." width="420"></picture>

[![CI](https://github.com/lboc80/insidefolio/actions/workflows/ci.yml/badge.svg)](https://github.com/lboc80/insidefolio/actions/workflows/ci.yml)
[![Coverage](https://codecov.io/gh/lboc80/insidefolio/graph/badge.svg)](https://codecov.io/gh/lboc80/insidefolio)
[![PyPI](https://img.shields.io/pypi/v/insidefolio)](https://pypi.org/project/insidefolio/)
[![Python](https://img.shields.io/pypi/pyversions/insidefolio)](https://pypi.org/project/insidefolio/)
[![Docker Hub](https://img.shields.io/docker/v/lboc80/insidefolio?sort=semver&label=docker)](https://hub.docker.com/r/lboc80/insidefolio)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue)](https://github.com/lboc80/insidefolio/blob/master/LICENSE)

Broker-agnostic portfolio analysis. Give it your positions as a CSV, JSON or
YAML file and it writes a PDF (and optionally a Markdown) report with:

- **Allocation**: mean-variance and Black-Litterman optimal weights, blended
  with the fixed-income part (yield, duration), optionally net of capital-gains tax.
- **Risk**: contribution of each position to volatility, drawdowns, rolling windows.
- **Stress tests**: real historical replays and hypothetical scenarios.
- **Monte Carlo**: GBM, block bootstrap and multivariate projections, tail risk.
- **Exposure**: currency and factor betas.
- **Look-through**: what the ETFs actually hold (companies, countries, sectors),
  concentration, and how much your funds overlap.
- **Efficient frontier** with the capital market line and what-if scenarios.
- **Conclusions**: a rule-based reading of all the numbers (strengths, issues, notes).

The report is available in English and Italian. Every ticker, ISIN, bound,
proxy and scenario comes from your configuration or is inferred from the
portfolio file; nothing about a specific portfolio is hard-coded.

> Not financial advice, see [DISCLAIMER.md](https://github.com/lboc80/insidefolio/blob/master/DISCLAIMER.md). The numbers are
> statistical estimates on historical data and on your own assumptions.

## Table of contents

- [What it looks like](#what-it-looks-like)
- [Quick start](#quick-start)
- [Installation](#installation)
- [Command line](#command-line)
  - [Options of `analyze`](#options-of-analyze)
  - [Report sections](#report-sections)
  - [Look-through as a CSV](#look-through-as-a-csv)
- [Web page](#web-page)
- [Docker](#docker)
- [Portfolio file](#portfolio-file)
  - [CSV](#csv)
  - [JSON and YAML](#json-and-yaml)
- [Configuration](#configuration)
- [What it can analyse](#what-it-can-analyse)
  - [Single stocks](#single-stocks)
  - [Bonds](#bonds)
  - [Mutual funds](#mutual-funds)
  - [Currencies](#currencies)
  - [What is left out](#what-is-left-out)
- [Method in short](#method-in-short)
- [Pipeline architecture](#pipeline-architecture)
- [Data sources and privacy](#data-sources-and-privacy)
- [Development](#development)
- [License](#license)

## What it looks like

Pages of the report generated from the bundled example (a synthetic
portfolio, on simulated prices):

| | | |
|---|---|---|
| ![Cover](https://raw.githubusercontent.com/lboc80/insidefolio/master/examples/report-cover.png) | ![Allocation](https://raw.githubusercontent.com/lboc80/insidefolio/master/examples/report-allocation.png) | ![Risk](https://raw.githubusercontent.com/lboc80/insidefolio/master/examples/report-risk.png) |
| ![Efficient frontier](https://raw.githubusercontent.com/lboc80/insidefolio/master/examples/report-frontier.png) | ![Conclusions](https://raw.githubusercontent.com/lboc80/insidefolio/master/examples/report-conclusions.png) | |

## Quick start

Install it (Python 3.12 or later):

```bash
pip install insidefolio
```

Try it on the example, a synthetic portfolio. Download
[example_portfolio.csv](https://github.com/lboc80/insidefolio/blob/master/examples/example_portfolio.csv) and
[config.example.yaml](https://github.com/lboc80/insidefolio/blob/master/examples/config.example.yaml), then run
(it downloads real prices and holdings):

```bash
insidefolio analyze example_portfolio.csv --config config.example.yaml
```

This prints a summary in the terminal and writes
`portfolio-analysis_<date>.pdf` in the current folder.

For your own portfolio, write your positions in the
[portfolio file](#portfolio-file) format; the configuration is optional:

```bash
insidefolio analyze my_portfolio.csv
```

If you would rather not use the command line, there is a [web page](#web-page).
If you would rather not install Python, there is a [Docker image](#docker).

## Installation

```bash
pip install insidefolio            # the command line
pip install "insidefolio[web]"     # also the local web page
pip install "insidefolio[excel]"   # also the fund holdings published in Excel
```

The `excel` extra reads the holdings that some issuers publish as an Excel
file: the Xtrackers and SPDR sources of the configuration, and any `.xlsx` or
`.xls` file you put in `holdings/` (the `holdings_dir` folder). Without it, such
a fund falls back to the next source in its list, or is left out of the
look-through with a warning. The Docker image already includes it.

From a clone of the [repository](https://github.com/lboc80/insidefolio):
`pip install .`

## Command line

```bash
insidefolio analyze my_portfolio.csv --config my_config.yaml
```

### Options of `analyze`

| Option | Meaning |
|---|---|
| `--config FILE` | YAML file that overrides what is inferred from the portfolio (see [Configuration](#configuration)). |
| `--format pdf\|md\|both\|none` | Report to write (default `pdf`; `none` for the terminal summary only). |
| `--out DIR` | Folder for the report files (default: the current folder). |
| `--sections a,b,3` | Only these sections, by name or number. The conclusions are always included. |
| `--language en\|it` | Report language (default: the configuration's `report.language`, else English). |
| `--as-of YYYY-MM-DD` | Analysis date (default: the extraction date of the portfolio file). Later prices and exchange rates are not used. |
| `--json FILE` | Also write the full results as JSON. The figures of the whole portfolio, as in the report, are under `with_fixed_income`; the ones next to it are about funds and stocks alone. |
| `--check` | Show what is inferred from the portfolio and stop. |
| `--quiet` | Plain log lines instead of a progress bar. |

### Report sections

In report order: `black-litterman`, `monte-carlo`, `stress`, `risk`,
`currency`, `factors`, `concentration`, `frontier`, `conclusions`.

The Markdown report is a twin of the PDF: tables you can paste anywhere,
Mermaid diagrams where a chart allows it (GitHub, Obsidian, VS Code) and the
charts as PNG files in a `_charts` folder next to it.

### Look-through as a CSV

```bash
insidefolio holdings my_portfolio.csv --config my_config.yaml --out out/
```

This writes what your funds hold, company by company, to
`holdings_lookthrough_<date>.csv`.

## Web page

A small local page to upload the portfolio file, or to type the positions one
row at a time, and download the same PDF report:

```bash
pip install "insidefolio[web]"
insidefolio web
```

Then open <http://localhost:8080> (`--port` changes it). **The page has no
login: keep it on your computer.**

A typed position needs the ISIN, the quantity and the average cost; the name is
optional. A fund is worth its quantity at the last price in euro (see
[Currencies](#currencies)). When that price cannot be converted, the fund is
valued at its average cost, with a warning.

The uploaded file is deleted as soon as the analysis ends, and the report some
time later. These environment variables change how the server works:

| Variable | Meaning |
|---|---|
| `PA_JOBS_DIR` | Folder for uploads and reports. Without it, they go to a temporary folder that is removed when the server stops. At start, the server deletes the job folders a previous run left there, and nothing else. |
| `PA_REPORT_MINUTES` | Minutes a report stays available (default 30). |
| `PA_MAX_JOBS` | Analyses waiting or running at once (default 4); past that the page answers 503. |

A portfolio file can be up to 1 MiB and a configuration up to 256 KiB. The
Monte Carlo and frontier sizes an uploaded configuration may set are limited
too, and its file paths and API-key variable are replaced by the server's own.

## Docker

The image `lboc80/insidefolio` holds the command line and the web page
(Linux, `amd64` and `arm64`). Try it on the bundled example:

```bash
docker run --rm -v "$PWD/out:/out" lboc80/insidefolio analyze examples/example_portfolio.csv \
  --config examples/config.example.yaml --out /out
```

On your own files, mount them read-only and mount an output folder:

```bash
docker run --rm \
  -v "$PWD/my_portfolio.csv:/data/portfolio.csv:ro" \
  -v "$PWD/my_config.yaml:/data/config.yaml:ro" \
  -v "$PWD/out:/out" \
  lboc80/insidefolio analyze /data/portfolio.csv --config /data/config.yaml --out /out
```

The web page, reachable from your computer only:

```bash
docker run --rm -p 127.0.0.1:8080:8080 lboc80/insidefolio web --host 0.0.0.0
```

From a clone of the repository, `docker compose up --build` starts the web page
and `docker build -t insidefolio .` builds the image.

## Portfolio file

One format, written as CSV, JSON or YAML (told apart by the file extension).
The same synthetic portfolio is in
[CSV](https://github.com/lboc80/insidefolio/blob/master/examples/example_portfolio.csv),
[JSON](https://github.com/lboc80/insidefolio/blob/master/examples/example_portfolio.json) and
[YAML](https://github.com/lboc80/insidefolio/blob/master/examples/example_portfolio.yaml).

### CSV

The CSV is `;`-separated, with a dot as decimal mark and no thousands separator:

```text
portfolio nr 3
2026-12-21T10:30:00Z
instrument;ticker;isin;price;change_pct;quantity;load_value;market_value;unrealized_pl;unrealized_pl_pct;daily_pl;avg_cost;bid;ask;currency
ISHARES CORE MSCI WORLD UCITS ETF USD ACC;EUNL;IE00B4L5Y983;98.42;0.35;520;43732;51178.4;7446.4;17.03;179.12;84.1;98.41;98.43;EUR
BTP VALORE SC GIU27 EUR CUM;;IT0005547408;101.35;;8000;8000;8108;;;;100;;;EUR
CASH;;;;;;;2603.1;;;;;;;EUR
```

- Line 1, optional: a label, shown under the title of the report.
- Line 2: the extraction time, ISO 8601 in UTC.
- Line 3: the header. Columns are matched by name, in any order.
  `ticker`, `change_pct`, `unrealized_pl`, `unrealized_pl_pct`, `daily_pl`, `bid`
  and `ask` may be left out; the others must be there.
- One row per position. `isin`, `quantity` (above zero) and `avg_cost` must be
  filled in. An empty `price` or `market_value` means "value it from market prices";
  `instrument` defaults to the ISIN and `currency` to EUR. For a bond, the
  quantity is the nominal and the prices are per 100.
- The cash, if any: a row with `instrument` set to `CASH`, no ISIN and the amount
  in `market_value`.

### JSON and YAML

They use the same names, with the label, the time and the cash at the top:

```yaml
label: portfolio nr 3            # optional
extracted_at: '2026-12-21T10:30:00Z'
cash: 2603.1                     # optional
positions:
  - instrument: ISHARES CORE MSCI WORLD UCITS ETF USD ACC
    ticker: EUNL
    isin: IE00B4L5Y983
    price: 98.42
    quantity: 520
    load_value: 43732
    market_value: 51178.4
    avg_cost: 84.1
    currency: EUR
```

## Configuration

The configuration is optional. Without it, the tool infers tickers (through
OpenFIGI), bounds, cash-like funds and currency exposure from the portfolio, and
tells you what it inferred. To see only that, and stop:

```bash
insidefolio analyze my_portfolio.csv --check
```

A YAML file overrides any of it. Write only the keys you want to change:

| Key | What it sets |
|---|---|
| `portfolio` | How the portfolio file is read, such as what to do with an unknown ISIN. |
| `instruments` | Funds and stocks, by ISIN: ticker, proxy, bounds, currency exposure, tax rate. |
| `bonds` | The exact terms of a bond. |
| `views` | Your views for Black-Litterman. |
| `scenarios` | The what-if scenarios. |
| `model` | Parameters of the estimates, the optimisers and the simulations. |
| `sources` | Where prices, holdings and bond terms come from. |
| `report` | Language and title of the report. |

See [examples/config.example.yaml](https://github.com/lboc80/insidefolio/blob/master/examples/config.example.yaml)
for a complete, commented reference. The same file can serve a portfolio that
changes: the entry of a position you have sold is ignored.

## What it can analyse

It is built for **ETFs, single stocks and bonds**. Prices come from justETF and
Yahoo Finance, which cover what trades on an exchange.

### Single stocks

A stock needs nothing but its ISIN in the portfolio file, or a row on the web page.

- **Type**: OpenFIGI says whether the ISIN is a stock (common, preferred, ADR or
  REIT). When the type is unknown or the listings disagree, it is treated as a
  fund and the report says so; `security_type:` under `instruments:` settles it,
  the choice of the listing included, with no other key needed.
- **Price**: from its home exchange (Milan for an Italian stock, New York for a
  US one), else from a US exchange, else from the first listing with prices.
- **Look-through**: a stock is one company, added to the same company inside
  your ETFs. Its name, country and sector come from Yahoo; when Yahoo does not
  give them, the country comes from the ISIN and the report says it is an estimate.
- **Currency exposure**: that of its country.
- **Overlap**: stocks are left out of the overlap between funds. The report
  lists instead the companies you hold both directly and through funds.
- **Expected return**: for now, the same baseline as an ETF (see
  [docs/METHOD.md](https://github.com/lboc80/insidefolio/blob/master/docs/METHOD.md), section 2).

An `instruments:` entry of your own always wins over what is inferred.

### Bonds

Bonds, government or corporate, need no configuration and no price history.
They are analysed next to funds and stocks: the portfolio must hold at least one.
Their coupon, maturity and coupon frequency come from Borsa Italiana when the
bond trades on MOT or EuroTLX, else from OpenFIGI; the nominal held comes from
the portfolio file.

- Rising coupons, loyalty premiums, inflation indexation and currency risk are
  not modelled, and the report says so for each bond concerned.
- A floating-rate bond listed on Borsa Italiana is modelled at today's rate,
  with a duration of one coupon period. Other floating-rate bonds and perpetual
  ones are left out.
- A `bonds:` entry in the configuration gives the exact terms.

### Mutual funds

**Most mutual funds cannot be analysed.** Their company publishes a value every
day, but neither price source carries its history, Borsa Italiana's fund pages
give recent values only, and the program cannot read prices from a file of your
own. A mutual fund that does have prices is analysed, but usually without
holdings for the look-through and, unless you configure `currency_exposure`, as
if it were all in its quote currency.

### Currencies

Every price is converted to euro before it is used, from the currency it was
served in: for Yahoo, the one Yahoo declares for the listing (London lists in
dollars, pounds and pence alike), else the one its exchange implies. Dollars are
converted with the ECB rate (or Yahoo's), every other currency with Yahoo's
daily `EUR<currency>=X` rate, and pence are divided by 100.

A price whose currency is not known, or whose rate is missing, is left as it is
for the returns and never used to value the position, which keeps the value in
your file; the report says so.

The average cost of a line is in the currency of the line (`currency`), and is
converted at the rate of the analysis date. A line with no market value and no
exchange rate is left out.

The currency exposure of a fund is a different matter from its quote currency.
It comes from:

- your `currency_exposure`, when you set one;
- its description, for a hedged fund ("EUR Hedged", "EUR Daily Hedged",
  "EUR (Hedged)", "EUR-H", "USD Hedged to EUR", UBS "hEUR") and for a bond,
  money-market or commodity fund (a gold ETC quoted in euro counts as dollars);
- its holdings, for an equity fund.

See [docs/METHOD.md](https://github.com/lboc80/insidefolio/blob/master/docs/METHOD.md), section 10.

### What is left out

A fund with no usable price history is **left out**: fewer than 30 daily prices
that can be converted to euro, and no proxy with data. So is a line that cannot
be identified. The report names each one with its value and weight, and every
figure is about the rest.

To include a fund, give it another `ticker:`, `ticker_alternatives:` or a
`proxy:` under `instruments:`; with a proxy its figures are the index's, not the
fund's. With a configuration of your own, a line that cannot be identified stops
the run unless you set `portfolio.unknown_isin: warn`.

## Method in short

- Expected returns are shrunk towards a long-term anchor; covariance uses
  Ledoit-Wolf shrinkage on weekly returns. Money-market funds keep their own
  variance, which shrinkage would overstate.
- Fixed income is kept outside the covariance and blended in by its yield and
  duration.
- The optimisers respect per-fund bounds; the risk-free rate is a single
  value across the whole analysis.
- Funds with a short history are extended with a long-history proxy index
  that you can name in the configuration.
- Overlap between funds is measured company by company, as the smaller of the
  two amounts held, so that it can be read as euro in common. A single stock
  is looked through as itself, one company at 100 %.

The choices and their caveats are described in [docs/METHOD.md](https://github.com/lboc80/insidefolio/blob/master/docs/METHOD.md).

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

## Data sources and privacy

The tool does not ship any market data. When you run it, it asks:

- **Yahoo Finance** (through `yfinance`) for prices;
- **OpenFIGI** to resolve ISINs to tickers (optional, an API key is read from
  the environment variable named in the configuration);
- **Borsa Italiana's public pages** for the terms of the bonds it lists (turn it
  off with `sources.borsa_italiana.enabled: false`);
- **ETF issuers' public pages** (iShares, Xtrackers, SPDR, and others),
  **justETF**, **etfcompare.eu** and the **ECB** data portal, for holdings,
  fund facts and rates.

These are third-party services with their own terms of use, which may restrict
automated access or reuse of the data. Check them before you run the tool, keep
the request rate polite (the tool spaces requests and caches what it
downloads), and do not redistribute the downloaded data. You can avoid any
issuer by supplying the holdings as files in the `holdings_dir` folder. The
test suite never contacts the network.

Your portfolio file and configuration stay on your machine; only the
identifiers of your funds and bonds (ISINs, tickers) are sent to the services
above.

## Development

See [CONTRIBUTING.md](https://github.com/lboc80/insidefolio/blob/master/CONTRIBUTING.md).

The web page uses [DaisyUI](https://daisyui.com), compiled into
`src/insidefolio/web/static/app.css` so that nothing is loaded from the
internet. After changing a template, rebuild it with Node 20 or later:
`cd web && npm install && npm run build:css`.

## License

GNU Affero General Public License v3, see [LICENSE](https://github.com/lboc80/insidefolio/blob/master/LICENSE).
