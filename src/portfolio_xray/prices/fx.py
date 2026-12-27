"""Currency conversion to EUR.

Every price series is converted once, where it is fetched
(``SeriesFetcher.get_eur``), from the currency it was served in
(:func:`series_currency`): a USD series is divided by the EUR/USD rate (USD
per EUR), which comes from the ECB when that source is configured and
available, otherwise from the Yahoo ``EURUSD=X`` series. A series in another
currency is divided day by day by Yahoo's ``EUR<currency>=X`` rate
(:func:`cross_to_eur`), after a price in hundredths (pence, ``GBp``) has been
divided by 100; the days before the first rate are dropped rather than
converted at a rate that did not exist. A rate that is not a finite number
above zero is no rate (:func:`valid_rate`). A series whose currency is not known,
or whose rate is not available, is left as it is, with a warning: its returns
can still be used, its level is not an amount in euro (see ``strict`` in
``SeriesFetcher.get_eur``).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import Final

import numpy as np
import pandas as pd

from portfolio_xray.diagnostics import Diagnostics, Severity
from portfolio_xray.instruments.exchanges import suffix_currency
from portfolio_xray.prices.base import Interval, PriceProvider, PriceSeries
from portfolio_xray.prices.ecb import EURUSD, EcbFxProvider

__all__ = [
    "FROM_TICKER",
    "SUBUNITS",
    "YAHOO_EURUSD",
    "cross_to_eur",
    "eurusd",
    "quote_currency",
    "series_currency",
    "to_eur",
    "valid_rate",
    "yahoo_rate_symbol",
]

YAHOO_EURUSD = "EURUSD=X"

#: Yahoo codes of a price in hundredths of a currency: code → (currency, divisor).
SUBUNITS: dict[str, tuple[str, float]] = {"GBp": ("GBP", 100.0), "GBX": ("GBP", 100.0)}


def yahoo_rate_symbol(currency: str) -> str:
    """Yahoo's symbol of the euro rate in ``currency`` (units per euro)."""
    return f"EUR{currency}=X"


class _FromTicker(Enum):
    TOKEN = 0


#: ``to_eur(currency=...)`` default: read the currency from the ticker.
FROM_TICKER: Final = _FromTicker.TOKEN


def valid_rate(rate: pd.Series | None) -> pd.Series | None:
    """``rate`` without the values nothing can be divided by (zero, negative,
    not finite), one per day and in date order; ``None`` when none is left. A
    day whose rate is dropped is converted like any day without one."""
    if rate is None:
        return None
    values = rate.to_numpy(dtype=float)
    out = rate[np.isfinite(values) & (values > 0)]
    out.index = pd.to_datetime(out.index)
    out = out[~out.index.duplicated()].sort_index()
    return out if len(out) else None


def eurusd(
    interval: Interval,
    ecb: EcbFxProvider | None,
    yahoo: PriceProvider | None,
    diagnostics: Diagnostics | None = None,
) -> pd.Series | None:
    """EUR/USD rate (USD per EUR) over the full history at ``interval``.

    The ECB source is used when configured (``ecb`` not ``None``) and
    available; otherwise Yahoo ``EURUSD=X``. ``None`` when neither answers
    with a :func:`valid_rate`.
    """
    rate: pd.Series | None = None
    if ecb is not None:
        fetched = ecb.fetch(EURUSD, "max", interval)
        rate = None if fetched is None else valid_rate(fetched.series)
        if rate is None and diagnostics is not None:
            diagnostics.info(
                "fx_fallback_yahoo", f"ECB EUR/USD rate unavailable: using Yahoo {YAHOO_EURUSD}"
            )
    if rate is None and yahoo is not None:
        fetched = yahoo.fetch(YAHOO_EURUSD, "max", interval)
        rate = None if fetched is None else valid_rate(fetched.series)
    return rate


def quote_currency(ticker: str, overrides: Mapping[str, str] | None = None) -> str | None:
    """Quote currency of a Yahoo ticker: the configured override first, then
    the exchange-suffix table; ``None`` when neither tells (London, an
    exchange not in the table)."""
    if overrides and ticker in overrides:
        return overrides[ticker]
    return suffix_currency(ticker)


def series_currency(found: PriceSeries, overrides: Mapping[str, str] | None = None) -> str | None:
    """Currency of the prices in ``found``; ``None`` when it is not known.

    A justETF series is in the currency the service reports (euro when it
    says nothing). A Yahoo series is in the currency of the listing actually
    served (the alternative one when Yahoo fell back to it): a configured
    override for that listing first, then the currency Yahoo declares for it
    (``found.currency``), then its exchange suffix. Codes are kept as given:
    ``GBp`` (pence) is not ``GBP``.
    """
    if found.source == "justetf":
        return found.currency or "EUR"
    used = found.resolved_symbol or found.symbol
    if overrides and used in overrides:
        return overrides[used]
    if found.currency:
        return found.currency
    return suffix_currency(used)


def to_eur(
    series: pd.Series | None,
    ticker: str,
    fx: pd.Series | None,
    currency_overrides: Mapping[str, str] | None = None,
    diagnostics: Diagnostics | None = None,
    enabled: bool = True,
    seen: set[str] | None = None,
    currency: str | _FromTicker | None = FROM_TICKER,
) -> pd.Series | None:
    """Convert a USD-quoted series to EUR (``price / EURUSD``).

    The currency is ``currency`` when given (see :func:`series_currency`;
    ``None`` means it is not known), else the quote currency of ``ticker``.
    EUR series and empty inputs are returned unchanged, as is everything when
    ``enabled`` is false. A currency other than USD is left as is with an
    ``fx_unsupported_currency`` note, an unknown one with an
    ``fx_unknown_currency`` warning, both once per ticker; a USD series
    without a rate is left as is with an ``fx_missing`` warning, once. Notes
    are recorded once per ``seen`` set (the caller keeps one per run);
    without ``seen`` every call records its note.
    """
    if series is None or len(series) == 0 or not enabled:
        return series
    if currency is FROM_TICKER:
        currency = quote_currency(ticker, currency_overrides)
    if currency == "EUR":
        return series
    if currency is None:
        _note_once(
            diagnostics,
            seen,
            f"unknown:{ticker}",
            "warning",
            "fx_unknown_currency",
            f"currency of {ticker} not known: its prices are used as quoted, not converted"
            " to EUR (set it in sources.ticker_currency_overrides)",
            ticker=ticker,
        )
        return series
    if currency != "USD":
        _note_once(
            diagnostics,
            seen,
            f"unsupported:{ticker}",
            "info",
            "fx_unsupported_currency",
            f"{currency}->EUR conversion not handled: {ticker} stays in {currency}",
            ticker=ticker,
            currency=currency,
        )
        return series
    rate = valid_rate(fx)
    if rate is None:
        _note_once(
            diagnostics,
            seen,
            "USD",
            "warning",
            "fx_missing",
            "EUR/USD rate unavailable: dollar prices are not converted to euro",
            ticker=ticker,
            currency="USD",
        )
        return series
    idx = pd.to_datetime(series.index)
    aligned = rate.reindex(rate.index.union(idx)).ffill().bfill().reindex(idx)
    out = pd.Series(
        series.to_numpy() / aligned.to_numpy(),
        index=series.index,
        name=getattr(series, "name", None),
    )
    return out.dropna()


def cross_to_eur(
    series: pd.Series,
    ticker: str,
    currency: str,
    rate: pd.Series | None,
    diagnostics: Diagnostics | None = None,
    seen: set[str] | None = None,
) -> pd.Series:
    """Convert a series in ``currency`` (neither euro nor dollar) to euro.

    A price in hundredths (:data:`SUBUNITS`) is first divided into its
    currency; ``rate`` is Yahoo's ``EUR<currency>=X``, units per euro. Each
    day is divided by the last rate known that day; days before the first rate
    are dropped (``fx_history_truncated``, once per ticker). Without a rate
    the series is returned as it is (``fx_rate_missing`` warning, once).
    """
    base, divisor = SUBUNITS.get(currency, (currency, 1.0))
    prices = series / divisor if divisor != 1.0 else series
    if base == "EUR":
        return prices
    known = valid_rate(rate)
    if known is None:
        _note_once(
            diagnostics,
            seen,
            f"rate:{ticker}",
            "warning",
            "fx_rate_missing",
            f"{ticker}: its prices are in {currency} and no {yahoo_rate_symbol(base)} rate is"
            " available, so they are not converted to euro",
            ticker=ticker,
            currency=currency,
        )
        return series
    idx = pd.to_datetime(series.index)
    aligned = known.reindex(known.index.union(idx)).ffill().reindex(idx)
    out = pd.Series(
        prices.to_numpy() / aligned.to_numpy(),
        index=series.index,
        name=getattr(series, "name", None),
    ).dropna()
    if len(out) and len(out) < len(series.dropna()):
        first = pd.Timestamp(out.index[0]).date().isoformat()
        _note_once(
            diagnostics,
            seen,
            f"truncated:{ticker}",
            "info",
            "fx_history_truncated",
            f"{ticker}: its {currency} prices are converted to euro from {first}, the first"
            f" {yahoo_rate_symbol(base)} rate; the history before is not used",
            ticker=ticker,
            currency=currency,
            start=first,
        )
    return out


def _note_once(
    diagnostics: Diagnostics | None,
    seen: set[str] | None,
    key: str,
    severity: Severity,
    code: str,
    message: str,
    **context: str,
) -> None:
    if seen is not None:
        if key in seen:
            return
        seen.add(key)
    if diagnostics is not None:
        diagnostics.add(code, message, severity, **context)
