# Method

What the analysis computes and, more importantly, the choices behind it. The
defaults quoted here live in `src/insidefolio/config/defaults.py` and
can be overridden in the configuration file.

None of this is advice. The numbers are estimates built on past prices and on
assumptions you can read below; see [DISCLAIMER.md](../DISCLAIMER.md). How to
change the defaults is in [CONFIGURATION.md](CONFIGURATION.md), and how the code
is organised in [ARCHITECTURE.md](ARCHITECTURE.md).

## 1. Covariance: Ledoit-Wolf on weekly returns

The covariance matrix of the funds drives the optimisers, the risk
decomposition and the Black-Litterman prior. It is estimated with the
Ledoit-Wolf shrinkage estimator (through PyPortfolioOpt), which pulls the noisy
sample covariance towards a structured target. With a handful of funds and a
few years of history the sample covariance is unstable; the shrunk one is not.

It is estimated on **weekly** returns (Friday closes), not daily ones. European
and US exchanges close at different times, so a daily series makes two funds
that hold the same companies look less correlated than they are: the US fund
reacts to news a day after the European one. A weekly bar absorbs that
offset. Weekly returns are annualised with a fixed factor of 52, so that windows
of different years annualise the same way. Set `weekly_covariance: false` to
use daily bars (factor 252).

**Money-market funds** keep their own sample variance. The shrinkage pulls every
variance towards the average one, which suits funds of similar risk but not a
fund that barely moves: next to equity funds its volatility would go from about
0.3 % to about 3 % a year, and it would seem to add risk to the portfolio. Set
`money_market_shrinkage: true` to shrink them like the others, as versions
before 0.3.1 did.

## 2. Expected returns

The historical annualised return (CAGR) of each fund is a poor forecast, so it
is shrunk towards a long-term anchor, clipped to a plausible band and then
discounted:

```
mu = clip(0.60 * CAGR + 0.40 * anchor, 1 %, 10 %) * 0.65
```

(defaults: `mu_shrink_historical`, `mu_shrink_anchor`, `mu_floor`, `mu_cap`,
`mu_discount`). The same estimator feeds the mean-variance optimiser and the
efficient frontier, so their Sharpe ratios can be compared.

**Single stocks** go through the same estimator, with the same anchor as a
fund: for now a stock uses the same baseline expected return as an ETF. Its
own history weighs 60 %, so a stock that rose a lot is still expected to earn
more than one that fell, but nothing in the estimate reflects that one company
is riskier to forecast than an index of hundreds.

**Money-market funds** are the exception: they are not expected to earn the
anchor. Their return is the yield measured on the last 91 days of prices,
compounded over the actual span. A measurement outside -2 % to 15 % is treated
as bad data, and so is a series that is missing or too short; in those cases the
risk-free rate is used and a diagnostic says so. By default they also keep
their current weight in every optimiser (`money_market_fixed_weight`).

## 3. Bonds stay outside the covariance

Individual bonds have little or no useful price history: a bond's price drifts
to par as it ages, so its return series says little about the next year. They
are therefore left out of the covariance matrix and handled separately:

- the **return** of a bond is its yield to maturity, computed from its cash
  flows and the settlement date, earned only until the bond is repaid; after
  maturity the money earns `risk_free_rate`. A bond bought at 95 and repaid at
  100 in two months yields about 35 % a year, but for two months, not for the
  whole one-year blend or the ten-year Monte Carlo. When no yield matches the
  bond's value (103 for a bond repaid at 100 tomorrow) a warning says so and
  the bond earns the risk-free rate; a bond a few days from maturity has a
  duration of days, discounted at the risk-free rate when its yield is below
  -50 %;
- the **volatility** is the `annual_vol` you give for that bond, or
  `fixed_income_vol_default` (4 %) when you give none; it is an input, not an
  estimate from prices;
- the equity sleeve and the fixed-income sleeve are then combined **assuming
  zero correlation between them**:

```
vol_total = sqrt( (share_equity * vol_equity)^2 + (share_bonds * vol_bonds)^2 )
```

Zero correlation is a declared assumption, not a fitted value. It is
convenient and often not far off, but in a rate shock stocks and bonds can fall
together, and the stress test (which applies the shock to both) is the place
to look for that. The same blend is used for the optimiser results, for the
Black-Litterman result and for the "how much do the bonds dilute the equity
risk" figure in the risk section.

## 4. Short histories: the splice

A fund launched two years ago has too little data for a covariance estimate or
a historical replay. If you name a proxy for it (`proxy` in the fund's
configuration, plus an optional `proxy_fallback`), the fund is extended
backwards:

1. the proxy's **returns** before the fund's first return are taken;
2. they are concatenated with the fund's own returns;
3. a price index (base 100) is rebuilt from the joined returns.

It splices **returns, not prices**, because the two series sit at different
price levels and a price splice would create a fake jump on the joining day.
Joining returns keeps continuity and relative amplitude, which is what
covariance and volatility need; the absolute level of the rebuilt index means
nothing.

The extension is skipped when the fund already has enough history (five times
`min_months_direct`, 24 months by default) or when the proxy adds nothing
earlier. Before the splice, the fund's own returns are compared with the
proxy's and any that diverge persistently (a level shift from a data error or a
currency mix-up) are replaced by the proxy's; the report lists how many. The
history source of each fund (`direct`, `extended:<proxy>`, `proxy:<proxy>`) is
shown in the report. The fund and its proxy are both in euro before their
returns are joined (see section 10), so that a US-dollar index does not add
currency noise to a euro fund.

The proxy is an assumption: the extended part is what the proxy did, not what
the fund would have done. Pick a proxy that tracks the same market.

**The common history.** Every position is measured on the same dates, so the
history starts at the latest first price, after any proxy extension. A stock
listed three months ago, even at 1 % of the portfolio, leaves three months for
the covariance, the drawdown and the rolling windows of the whole portfolio.
No price is invented and no position with a history of its own (at least 30 daily
prices in euro, proxy included) is left out. Instead the run warns when
one position, or a few that start within a year of each other, cut the history
by at least 12 months and to less than two thirds of what it would otherwise
be. The warning names the position, its weight, its first price, the start of
the common history (that of the latest position, so not always the same date)
and the start the history would have without it. When several positions are
young, each step says which others would have to go too. It appears in the risk section and in the conclusions,
and the conclusions say on how many months their figures rest. Positions that
share fewer than 30 days of prices cannot be measured together: the run stops and
names the two whose dates do not meet, or the one with a gap in its prices. The
days are counted in the panel the optimisations use: weekdays only, with a last
price held for at most 5 days.

## 5. One risk-free rate

`risk_free_rate` (3.5 % by default) is the single risk-free rate of the whole
analysis. It is used for the Sharpe ratio of the optimisers, of the frontier,
of the rolling windows, of the Monte Carlo and of the blended portfolio, and,
unless you set `black_litterman.prior_rf`, for the Black-Litterman prior. Two
rates in one report would make Sharpe ratios of different sections impossible
to compare, so the tool does not use two by accident. It is a number you
choose; there is no live feed.

## 6. Black-Litterman and the canonical Omega

The prior is the market-implied return (reverse optimisation with risk
aversion `delta`, 2.5 by default): either from your current weights
(`prior: portfolio`) or from a benchmark fund standing in for the market
(`prior: capm`; when that fund is not held the prior starts from the current
weights, with a warning). Your views, absolute ("fund A returns 8 %") or relative ("A
beats B by 2 %"), are blended in with a confidence between 0 and 1. A view on a
fund that is not held is ignored, with a warning.

The uncertainty of each view is the matrix Omega. Two methods are available
(`omega_method`):

- **canonical** (default): a diagonal Omega with `(1 - c) / c` for a view of
  confidence `c`;
- **idzorek**: Omega is derived so that the stated confidence is the share of
  the way the posterior moves from the prior to the view.

**The caveat.** The canonical value `(1 - c) / c` is a pure number, while the
uncertainty it stands for is a variance of annual returns, which for a single
fund is of the order of `tau x variance` (a few thousandths). At `c = 0.25`
Omega is 3, orders of magnitude larger than that, so such a view barely moves
the posterior. At confidences near 1 the view dominates. Confidence is
therefore not "how sure am I" in a calibrated sense: it is a dial whose effect
depends on the covariance. This is why the report prints, for every view, the
prior, the posterior, the stated `Q`, how much of the gap the posterior closed
and the Omega beside `tau x P Sigma P'`. Read that table, not the confidence
number. If you want confidence to mean what it says, use `idzorek`.

With no views the posterior equals the prior and the optimisation is run on it
directly.

## 7. Optimisers and the frontier

Mean-variance and Black-Litterman optimise for the maximum Sharpe ratio,
falling back to minimum volatility when the max-Sharpe solve fails; a
diagnostic says when that happened. Per-fund bounds come from `bounds_mode`
(default `fixed`: a band of +/- 5 points, `bounds_delta`, around the current
weight). In `fixed` mode the bounds in use (configured and inferred ones, for the
positions analysed, with the money market held at its weight) must leave room
for an allocation of 100 %: otherwise the run stops before the optimisers and
lists them. Loading the file only warns about bounds that could not all be met
together, as it does not know which positions are held. The tax-aware variant spreads the capital-gains tax paid on a sale over
`mv_cost_horizon_years` (10) so that a sale has to earn back its cost.

## 8. Look-through and the overlap rule

Each fund is expanded into its holdings, which are aggregated by company,
country and sector. A fund whose holdings are missing is **never**
redistributed over the other funds: it appears as an explicit "data not
available" row and lowers the coverage figure, which the report states.
Bond, commodity and other non-equity funds are not looked through at all, so
"share of the equity" is about equity funds and stocks only. The asset class
comes from the fund facts; for a fund you configure yourself, set
`asset_class`.

Two holdings are the same company when they share an ISIN or when their names,
without legal form, share class and accents, are equal ("Nestlé" and "Nestle").
A legal form written with dots counts as the same one without them ("Eni
S.p.A." and "ENI SPA" are Eni), while initials inside a name are kept, so two
different companies are not merged.

**Single stocks.** A position that OpenFIGI calls a stock (common, preferred,
ADR, REIT) is not a fund and has no holdings to fetch: it is looked through as
one row, itself, at 100 % and fully itemised, with its official name, ISIN,
country and sector. Country and sector come from Yahoo's company profile,
mapped onto the same country names and GICS sectors as the funds' holdings
("Consumer Defensive" is Consumer Staples), and kept on disk in
`holdings/stocks.json` for `lookthrough.cache_days`; a failed request is not
kept. When Yahoo gives no country, the ISIN's prefix stands in for it and the
report warns that it is an estimate (an ISIN says where a stock is registered,
which is usually but not always where the company is); a missing sector stays
unknown. Either way the stock counts as itemised. Because it shares its ISIN or
its name with the same company inside the funds, the two are added up: Apple
held directly and through a world ETF is one company in the tables. Stocks are
not part of the overlap between funds (no pair, matrix or Venn diagram); the
report lists instead the companies held both directly and through funds, with
the two amounts.

A stock's listing is the one on the home exchange of its ISIN (Milan for an
Italian stock, Madrid for a Spanish one, New York or Nasdaq for a US one), else
one on a US exchange, else the first in the usual order of exchanges; the US
composite quote is not used for a foreign stock, as it is an over-the-counter
line. The other listings of the same ISIN are kept as alternatives, tried in
turn when the first has no prices. A stock tries only these and those you
configure. A fund in Milan also tries the same symbol on Xetra, but for a stock
the same letters on another exchange may be another company.

A fund's daily prices lose any jump beyond a threshold that reverts within five
days, as that is bad data in a fund. A stock's prices keep theirs, because a
crash day that rebounds can be real. Only a price quoted a hundred times off
(pounds for pence) is put back on scale, and only when the rescaled prices join
the others. "A hundred" is meant within the noise of the series, the same
threshold used for the funds' jumps:

- the price jumps by a hundred and later jumps back by a hundred: the stretch
  between is rescaled. When a jump could belong to two stretches the shorter is
  the error, so a real collapse followed by one wrong day stays a collapse;
- it jumps up by a hundred once and nothing else is out of place: the earlier
  prices are rescaled, as no stock gains that much in a day (the unit changed, or
  a reverse split was not adjusted).

Any other move beyond 33 times in a day is kept as quoted. That includes a fall
of exactly 99 %, in any currency: a price declared in pence does not prove that
the fall is an error. The last price is therefore always the quoted one. The
report warns about every repair and every jump kept, because some cannot be told
apart: a London stock whose last days came in pounds looks like a collapse until
the prices go back, and an error that starts or ends on a day of a large real
move is not repaired. The daily prices decide, and the weekly and monthly ones
follow them.

**Overlap** between two funds answers "how much of these two is the same
thing, in euro". For every company held by both, the common part is the
**smaller** of the two amounts invested; summed over all companies it is the
shared amount. Taking the smaller is what makes the figure additive and
readable as money: if fund A holds 1,000 EUR of a company and fund B holds 300
EUR, 300 EUR is in common, not 650 or 1,300. It is also the area where the two
circles intersect in the Venn diagram (circle area = amount invested). Only the
itemised holdings count; residual rows ("other", cash) are not companies.
The shared amount is also given as a share of each fund.

Those figures depend on how much you invest in each fund: a small factor fund
next to a large world fund looks almost entirely contained in it, even when it
weighs its companies very differently. The **overlap of the weights** answers
the other question, "are these two the same fund?": it is the sum, company by
company, of the smaller of the two weights *inside the funds*, so it does not
change with the amounts (100 % = the same fund). The conclusions call two funds
duplicates only on this figure (`thresholds.overlap_high`, 50 %); a small fund
contained in a big one with different weights is reported as a tilt. When only
part of a fund is itemised the figure is a lower bound.

The portfolio-level summary counts a company as multiple when more than one
fund holds it, and measures the "double" money as what exceeds the largest
single holding of that company. A stock held directly does not make its
company multiple; it counts in the equity the stock is measured against.

## 9. Risk, stress and Monte Carlo

- **Historical replay** applies the returns of past episodes to today's
  weights; funds that did not exist then are covered by their proxy, and what
  could not be covered is reported as such, not zeroed silently. When less than
  90 % of the portfolio has data (`stress.min_coverage`) the scenario has no loss
  figure (n/a) and stays out of the average; above that, the loss is that of the
  covered part and is marked as underestimated.
- **Parametric scenarios** apply a market shock, an optional factor shock
  (sensitivities from a 5-year weekly regression, the factor purged of the
  market), a rate shock on bonds through their modified duration (the price moves by
  about `-duration x shock`), and per-fund extras.
- **Monte Carlo** runs three simulations with independent seeds (geometric
  Brownian motion, a block bootstrap of monthly market returns rescaled to
  the portfolio's expected return and volatility (with at least 120 months of
  market history; without one it draws from the portfolio's own monthly returns,
  and only when `steps_per_year` is 12), and a multivariate simulation), 10-year horizon, annual rebalancing by default. Seeds are fixed
  (`MC_SEED = 42`), so a run is reproducible. Each asset's expected return is
  multiplied by 0.70 and then limited to -2 % to 12 % (defaults). The summary includes the
  average of the worst 5 % of outcomes (CVaR 5 %). With a monthly
  `contribution`, the median CAGR is the money-weighted rate, the one annual
  rate that grows the starting value and every contribution to the median, so
  contributions are not counted as return; without contributions it is the
  plain `(median / start) ^ (1 / years) - 1`. Positions that share fewer than two
  monthly returns have no correlation to estimate, so nothing is simulated; below
  `min_months` (24) the report says that the correlations are unreliable.
- **Betas** (the market beta of the parametric scenarios, the factor
  sensitivities and the factor betas of the exposure section) are regressions
  of the fund on the market and the factors, all in euro (section 10).

## 10. Currencies

**Every price is in euro, converted once.** Each series is converted where it
is fetched, from the currency it was served in, before covariance, drawdown,
the stress replay, the betas, the Monte Carlo or the mark-to-market see it:

- a justETF series is already in euro and is left alone;
- a Yahoo series is in the currency of the listing actually served: when the
  requested listing has no data and Yahoo serves another one
  (`ticker_alternatives`), that one's currency counts. That currency is, in
  this order: a `sources.ticker_currency_overrides` entry for the served
  listing; the currency Yahoo declares for it (its history metadata, asked
  once per listing); the currency of its exchange, for exchanges that trade in
  one (`.DE`, `.MI`, `.PA` → EUR, `.SW` → CHF, `.ST` → SEK, no suffix → USD...).
  London (`.L`) is not one: it lists in dollars, pounds and pence. Codes are
  kept as given, so `GBp` (pence) is not `GBP`;
- a dollar series is divided by the EUR/USD rate of the same interval (ECB when
  `sources.fx_from_ecb`, else Yahoo `EURUSD=X`);
- any other currency is divided by Yahoo's `EUR<currency>=X` rate of the same
  interval (`EURCHF=X`, `EURGBP=X`, `EURJPY=X`...), asked once per currency and
  interval. Subunits are brought to their currency first: `GBp` and `GBX`
  (pence) are divided by 100 and then converted as pounds. A day with no rate
  takes the last earlier one; the days before the first rate Yahoo has are
  dropped, never filled with a later rate, and the report says from when the
  series starts. A rate that is zero, negative or not a number, from the ECB
  or Yahoo, counts as no rate for that day. When too few days are left (fewer
  than 30, after any proxy extension) the position is left out, with the reason. When the rate is missing altogether, for the dollar as for the
  others, the series stays in its currency, with a warning;
- a series whose currency is not known (an exchange not in the table, a London
  listing Yahoo says nothing about) is not converted either, with a warning:
  set its currency in `sources.ticker_currency_overrides`.

A series left in its currency still gives returns, which only miss the exchange
rate. Its last price is not an amount in euro, so it never updates the value of
a position: that stays the one in the file (or the average cost, for a position
typed without a value), and the report says so. The value itself is kept, not
the quantity times the file's price, which may be rounded: every section uses
the same amount.

With an analysis date in the past, prices and rates stop there: weekly and
monthly bars are rebuilt from the daily ones up to that day. Later prices are
dropped before any repair, so a jump is judged only by what was known on the
date: one that reverts afterwards stays as quoted. A price source with nothing
up to that day gives way to the next one.

The disk cache (`sources.price_cache_dir`) keeps the whole series of each
source, as served and with its currency; cuts and repairs are made when it is
read. It therefore serves any date and any `model.spike_threshold`. Failures are
not kept on disk: a fund the first source does not have is asked again at every
run. A Yahoo entry written by an earlier version is fetched again.

`model.proxies_in_eur: false` turns the whole conversion off: every series is
then used as quoted, as the legacy script did for the funds' own series. The
last price that updates the value of a position is converted all the same.

Regressing a euro fund on a dollar market reads the exchange rate as part of
the fund's return: the euro tends to rise against the dollar when markets do,
so the beta comes out too low (a world fund around 0.75 against an index it
tracks). With both in euro a fund identical to the market has beta 1. The
shocks of the parametric scenarios (`market_shock`, a factor's `shock`) are
therefore falls **in euro** of the market and factor indices.

On weekly returns a world fund still shows a beta somewhat below 1 against a
US-listed world index (VWCE on ACWI: about 0.92 from the justETF NAV, 0.81 from
the Xetra close, 0.985 on monthly returns): a European price is set hours
before the American close, so part of a week's move shows up the week after.
That is a timing effect, not a currency one.

Only price series of assets should be converted: a rate or volatility index
(`^TNX`, `^VIX`) used as a scenario factor would be divided by the EUR/USD rate
too. None of the defaults is one.

**Currency exposure.** It is the currency of what a fund holds, not the one it
is quoted in. A single stock counts in the currency of its company's country
(Nestlé is francs, Apple dollars, also when bought in Milan), unless you
configure `currency_exposure`. For each fund, in this order:

1. the `currency_exposure` you configure, always;
2. a currency hedge in its name, for any fund, equity included: "EUR Hedged",
   "EUR-Hedged", "EUR Hdg", "EUR Daily (or Monthly) Hedged", "EUR (Hedged)",
   "EUR-H", "Hedged (to) EUR", the UBS "hEUR" ("hUSD", "hGBP", "hCHF"...).
   "Hedged to" names the currency hedged into: "USD Hedged to EUR" is euro.
   "Unhedged", "Non-Hedged", "Not Hedged" and names such as "EUR High Yield"
   are not hedges. Both names are read: the one
   in the portfolio file and the official one in the fund facts, kept as `name`
   in the inferred instrument (brokers abbreviate it: "WT PHYS GOLD EUR" is
   "WisdomTree Physical Gold - EUR Daily Hedged");
3. for a bond or money-market fund, the currency of its investment focus in the
   fund facts (`Bonds, USD, World` → USD), kept as `focus` in the inferred
   instrument;
4. for a commodity fund, the dollar the commodities are priced in;
5. for an equity fund, the countries of its holdings;
6. otherwise the quote currency, with a warning; when the ticker does not tell
   it (a London listing), `OTHER`, with a warning.

Cases 2 to 4 and 6 are stated in the currency section of the report. A bond
fund whose focus names no currency (`Bonds, World`) falls to the quote
currency.

## 11. What this cannot tell you

- Estimates rest on at most ten years of prices, in a period that was not
  typical. Parameters are shrunk and discounted on purpose, but nothing makes
  them forecasts.
- Funds with a proxy-extended history are partly a model of the proxy.
- Look-through uses the latest published holdings, which may lag by weeks, and
  is only as complete as the files it finds.
- Taxes are a flat rate per fund; they are not a tax computation. A cost in
  another currency is converted at the rate of the analysis date, as the file
  does not say when the position was bought.
