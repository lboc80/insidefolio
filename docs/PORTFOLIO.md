# Portfolio file

How to write the portfolio file, and what the tool does with each kind of
instrument in it.

- [The smallest file](#the-smallest-file)
- [CSV](#csv)
- [JSON and YAML](#json-and-yaml)
- [Fields](#fields)
- [ETFs](#etfs)
- [Single stocks](#single-stocks)
- [Bonds](#bonds)
- [Mutual funds](#mutual-funds)
- [Currencies](#currencies)
- [What is left out](#what-is-left-out)

There is one format, written as CSV, JSON or YAML and told apart by the file
extension (`.csv` or `.txt`, `.json`, `.yaml` or `.yml`). The export of a broker
has to be converted to it first. The same synthetic portfolio is in
[CSV](../examples/example_portfolio.csv),
[JSON](../examples/example_portfolio.json) and
[YAML](../examples/example_portfolio.yaml).

## The smallest file

A position needs its ISIN, the quantity and the average cost. The value is then
worked out from market prices:

```yaml
extracted_at: '2026-12-21T10:30:00Z'
positions:
  - isin: IE00B4L5Y983
    quantity: 520
    avg_cost: 84.1
```

For a bond, write its name in `instrument` too (for example `BTP Valore Giu27`):
when OpenFIGI does not know the ISIN, the name is what tells that it is a bond.
Without it, the line may be left out.

At least one position must be a fund or a stock: bonds and cash are analysed
only next to them. An ISIN can appear only once, so add up the lines of the same
instrument.

## CSV

The CSV is `;`-separated, in UTF-8, with a dot as decimal mark and no thousands
separator:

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
- Line 3: the header. Columns are matched by name, in any order. `ticker`,
  `change_pct`, `unrealized_pl`, `unrealized_pl_pct`, `daily_pl`, `bid` and `ask`
  may be left out; the others must be there, even if their cells are empty. An
  unknown column is an error.
- One row per position.
- The cash, if any: a row with `instrument` set to `CASH`, no ISIN and the amount
  in `market_value`.

## JSON and YAML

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

Here every field but `isin`, `quantity` and `avg_cost` may be left out.

## Fields

| Field | Meaning | If empty |
|---|---|---|
| `isin` | The ISIN of the instrument. | Error |
| `quantity` | Units held, above zero. For a bond, the nominal. | Error |
| `avg_cost` | Average purchase price per unit, above zero, in the currency of the line. For a bond, per 100 of nominal. | Error |
| `instrument` | Name of the instrument. Write it for a bond. | The ISIN |
| `price` | Last price, same convention as `avg_cost`. | Worked out from the value, or taken from the market |
| `market_value` | Value of the position in euro. | Worked out from market prices |
| `currency` | Currency of the line, as a three-letter code. | `EUR` |

The other columns are accepted, so that a file can keep them, but the analysis
does not use them. The time in `extracted_at` also sets the analysis date, unless
you give `--as-of`.

A position without a value is worth its quantity at the last price in euro, when
it is a fund or a stock. When that price cannot be converted to euro, or is
missing, it is valued at its average cost, with a warning. A bond without a value
is worth its nominal at its average cost.

A value you do give is the reference: a market price more than 15 % away from it
is not trusted, and the report says so.

## ETFs

Their ISIN is enough. Prices come from justETF, then from Yahoo Finance. The
holdings are looked up by ISIN on etfcompare.eu, unless the configuration names
another source or you put a file in `holdings/` (see
[Holdings files and cache](USAGE.md#holdings-files-and-cache)).

Bond, commodity and money-market funds are analysed too, but are not looked
through.

## Single stocks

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
  [METHOD.md, section 2](METHOD.md#2-expected-returns)).

An `instruments:` entry of your own always wins over what is inferred.

## Bonds

Bonds, government or corporate, need no configuration and no price history.
Their coupon, maturity and coupon frequency come from Borsa Italiana when the
bond trades on MOT or EuroTLX, else from OpenFIGI; the nominal held comes from
the portfolio file.

- Rising coupons, loyalty premiums, inflation indexation and currency risk are
  not modelled, and the report says so for each bond concerned.
- A floating-rate bond listed on Borsa Italiana is modelled at today's rate,
  with a duration of one coupon period. Other floating-rate bonds and perpetual
  ones are left out.
- A [`bonds:` entry](CONFIGURATION.md#terms-of-a-bond) in the configuration gives
  the exact terms, rising coupons and premium included.

## Mutual funds

**Most mutual funds cannot be analysed.** Their company publishes a value every
day, but neither price source carries its history, Borsa Italiana's fund pages
give recent values only, and the program cannot read prices from a file of your
own. A mutual fund that does have prices is analysed, but usually without
holdings for the look-through and, unless you configure `currency_exposure`, as
if it were all in its quote currency.

## Currencies

All results are in euro. Every price is converted to euro before it is used,
from the currency it was served in: for Yahoo, the one Yahoo declares for the
listing (London lists in dollars, pounds and pence alike), else the one its
exchange implies. Dollars are converted with the ECB rate (or Yahoo's), every
other currency with Yahoo's daily `EUR<currency>=X` rate, and pence are divided
by 100.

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

See [METHOD.md, section 10](METHOD.md#10-currencies).

## What is left out

A fund with no usable price history is **left out**: fewer than 30 daily prices
that can be converted to euro, and no proxy with data. So is a line that cannot
be identified. The report names each one with its value and weight, and every
figure is about the rest.

To include a fund, give it a `proxy:`, `ticker_alternatives:` or another
`ticker:` under `instruments:`, as in
[this example](CONFIGURATION.md#listing-proxy-and-tax-rate); a `ticker:` needs
`bounds:` too. With a proxy, the figures before the fund's own prices, or all of
them when it has none, are those of the index and not of the fund.

Once the configuration has an entry under `instruments:`, a line that cannot be
identified stops the run instead, unless you set
[`portfolio.unknown_isin: warn`](CONFIGURATION.md#lines-that-cannot-be-identified).
