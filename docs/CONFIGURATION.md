# Configuration

The configuration is an optional YAML file, passed with `--config` on the
command line or uploaded on the web page next to the portfolio. This page says
what happens without one and shows the changes people need most. Every key, with
its default, is in the commented
[config.example.yaml](../examples/config.example.yaml).

- [Without a configuration](#without-a-configuration)
- [How the file works](#how-the-file-works)
- [Examples](#examples)
- [On the web page](#on-the-web-page)

## Without a configuration

The tool infers from the portfolio:

- the **ticker** of each fund and stock, and whether it is a fund or a stock,
  through OpenFIGI;
- the **terms of each bond**, from Borsa Italiana or OpenFIGI;
- the **bounds** of the optimisers: the current weight, plus or minus 5 points;
- which funds are **cash-like** (money market, overnight);
- what each fund **invests in**, and a long-history **proxy** for a fund that is
  too young;
- the **currency exposure** of each fund (see
  [Currencies](PORTFOLIO.md#currencies)).

To see the tickers, the bounds, the cash-like funds and the lines that could not
be identified, and stop there:

```bash
insidefolio analyze my_portfolio.csv --check
```

The check does not look at how much price history there is, so a fund that passes
it can still be left out later. It contacts the same services as an analysis to
identify what you hold. The report names everything that is
left out.

These have no default, and appear in the report only if you write them:

- your [views](#views) for Black-Litterman;
- the [what-if scenarios](#what-if-scenarios) on the efficient frontier;
- the [hypothetical stress scenarios](#hypothetical-stress-scenarios). The
  historical ones (2008, Covid 2020, 2022) are always there.

## How the file works

| Key | What it sets |
|---|---|
| `portfolio` | What to do with an ISIN that cannot be identified. |
| `instruments` | Funds and stocks, by ISIN: ticker, proxy, bounds, currency exposure, tax rate. |
| `bonds` | The exact terms of a bond. |
| `views` | Your views for Black-Litterman. |
| `scenarios` | The what-if scenarios. |
| `model` | Parameters of the estimates, the optimisers and the simulations. |
| `sources` | Where prices, holdings and bond terms come from. |
| `report` | Language, title and sections of the report. |

- **Write only what you want to change.** A misspelled or repeated key is an error, not
  ignored.
- **A list replaces the default list.** With one scenario under
  `model.stress.historical`, the three default ones are gone.
- **The file can outlive a position.** The entry of something you have sold is
  ignored, so one file can serve a portfolio that changes.
- **Funds and stocks can be named** by ISIN or by ticker, with or without the
  exchange suffix. When a short ticker could mean two positions, the report says
  so and asks for the full one.

An entry under `instruments` needs more care, because it takes the place of most
of what would be inferred for that ISIN:

- Without a `ticker`, the ticker, the type and the bounds are still inferred.
  The rest is not. Write again what applies: `cash_like: true` for a
  money-market fund, `asset_class: bond` or `commodity` for a fund that does not
  hold shares, and the `proxy`.
- With a `ticker`, nothing is inferred. On top of the above, write
  `security_type: common_stock` (or another type) for a single stock, which
  otherwise counts as a fund, and the `bounds`. Without bounds the file is
  refused, unless `model.bounds_mode: weight_pm` makes all of them follow the
  current weights.

When you name a fund or a stock that has no entry under `instruments`, the
command line may print that it "is not a configured instrument" and that a view
or a scenario "will be skipped". That check comes before the inference: what you
hold is still found, and the report names what was really skipped.

## Examples

The values are examples, not suggestions. The instruments are those of the
[example portfolio](../examples/example_portfolio.csv).

### Listing, proxy and tax rate

```yaml
instruments:
  IE00BF4RFH31:                 # a fund: choose the listing and the proxy
    ticker: IUSN.DE
    bounds: [0.00, 0.15]        # smallest and largest weight among funds and stocks
    proxy: SCZ                  # stands in for the history the fund does not have
    proxy_fallback: IWM         # used where the proxy has no data either
  LU0290358497:                 # a money-market fund: its own tax rate
    cash_like: true             # to be written again, as the entry replaces it
    tax_rate: 0.142
```

Other useful keys: `ticker_alternatives` (the same fund on other exchanges),
`currency_exposure`, `holdings_sources` (where its holdings come from) and
`security_type` (`fund`, `common_stock`, `preferred`, `adr` or `reit`, when
OpenFIGI cannot tell).

### Terms of a bond

An entry under `bonds` replaces what would be downloaded, and can describe rising
coupons and a loyalty premium. The nominal is the one written here, not the
quantity in the portfolio file.

```yaml
bonds:
  - isin: IT0005547408
    name: BTP VALORE GIU27
    kind: step_up               # or zero_coupon, or fixed_coupon with coupon_pct
    nominal: 8000
    accrual_start: 2023-06-13
    maturity: 2027-06-13
    coupon_freq: 4
    step_up:
      - {start: 2023-06-13, end: 2025-06-13, rate: 0.0325}
      - {start: 2025-06-13, end: 2027-06-13, rate: 0.0400}
    final_premium_pct: 0.5      # percent of the nominal, at maturity
```

### Views

With a `benchmark` the view is relative, without one it is absolute. By default a
view with a low confidence moves the weights very little:
[METHOD.md, section 6](METHOD.md#6-black-litterman-and-the-canonical-omega)
explains why and what to use instead.

```yaml
views:
  - asset: IE00B3WJKG14         # does better than the world fund by 3 % a year
    benchmark: IE00B4L5Y983
    expected_return: 0.03
    confidence: 0.25
  - asset: IE00BKM4GZ66         # returns 6 % a year
    expected_return: 0.06
    confidence: 0.40
```

Both numbers can also be percentages: `0.03`, `"0.03"` and `"3%"` are the same,
and so is `3`, because a number above one is read as a percentage. Exactly `1` is
100 %; for one percent write `0.01` or `"1%"`.

### What-if scenarios

With `core`, scenarios are generated from the portfolio: sell each fund that is
not core and buy the first core fund, sell all of them, merge the core funds.
Money-market funds are never moved. Under `frontier` you write your own.

```yaml
scenarios:
  core: [IE00B4L5Y983, IE00B5BMR087]
  frontier:
    - name: New money 10k, world and emerging markets
      new_money: 10000
      buy: {IE00B4L5Y983: 0.8, IE00BKM4GZ66: 0.2}
    - name: Sell the small caps for the world fund
      sell: {IE00BF4RFH31: all}     # or an amount in euro
      buy: {IE00B4L5Y983: 1.0}
```

### Hypothetical stress scenarios

Each one applies a fall of the market through the beta of each position, a change
in interest rates through the duration of the bonds and, if you want, a fall of
one factor.

```yaml
model:
  stress:
    parametric:
      - name: Technology falls 30 %
        market_shock: -0.12
        factor: {ticker: QQQ, shock: -0.30}
      - name: Moderate stagflation
        market_shock: -0.15
        rate_shock_bps: 150
```

### Model and report

```yaml
model:
  risk_free_rate: 0.025         # one rate for the whole analysis
  tax_default_rate: 0.26        # tax on gains, for funds without their own rate
  bounds_mode: weight_pm        # bounds always follow the current weights...
  bounds_delta: 0.10            # ...plus or minus 10 points
  monte_carlo:
    horizon_years: 15
    contribution: 200           # added every month
sources:
  price_cache_dir: .cache/prices    # keep the prices on disk between runs
report:
  language: it
  title: My portfolio
  sections: [risk, stress]      # the conclusions are always included
```

The meaning of the model parameters, and the reasons for their defaults, are in
[METHOD.md](METHOD.md).

### Lines that cannot be identified

Without any entry under `instruments`, a line that cannot be identified is left
out with a warning. As soon as there is one, the tool assumes that the file
describes the portfolio and stops instead. To go on without the line:

```yaml
portfolio:
  unknown_isin: warn
```

## On the web page

The server can be shared, so an uploaded configuration is limited:

- these are replaced by the server's own: `model.lookthrough.holdings_dir`,
  `sources.price_cache_dir`, `sources.openfigi.cache_file` and
  `sources.openfigi.api_key_env`;
- the language chosen on the page wins over `report.language`;
- larger simulations than these are refused:

| Key under `model` | At most |
|---|---|
| `monte_carlo.n_simulations` | 20,000 |
| `monte_carlo.n_simulations_multivariate` | 10,000 |
| `monte_carlo.horizon_years` | 50 |
| `monte_carlo.steps_per_year` | 52 |
| `frontier.n_portfolios` | 200,000 |
| simulations x `horizon_years` x `steps_per_year`, for each of the two numbers of simulations | 6,000,000 |

The last one is, for example, 10,000 simulations of 50 years in monthly steps.
