"""Exchange conventions: OpenFIGI exchange codes, Yahoo suffixes, quote
currencies and alternative listings.

Tables here describe markets, not the user's portfolio; per-instrument
overrides come from the configuration.
"""

from __future__ import annotations

import re

__all__ = [
    "EXCHANGE_CODE_TO_SUFFIX",
    "HOME_EXCHANGES",
    "SUFFIX_CURRENCY",
    "US_EXCHANGES",
    "alternatives",
    "exchange_suffix",
    "suffix_currency",
    "suffix_of",
    "yahoo_symbol",
]

#: OpenFIGI ``exchCode`` → Yahoo Finance ticker suffix.
EXCHANGE_CODE_TO_SUFFIX: dict[str, str] = {
    "IM": ".MI",  # Borsa Italiana
    "GY": ".DE",  # Xetra
    "GR": ".DE",  # Xetra (alternative code)
    "LN": ".L",  # London Stock Exchange
    "NA": ".AS",  # Euronext Amsterdam
    "FP": ".PA",  # Euronext Paris
    "SW": ".SW",  # SIX Swiss Exchange
    "SE": ".SW",
    "US": "",  # US consolidated
    "UN": "",  # NYSE
    "UW": "",  # Nasdaq
    "UA": "",  # NYSE American
    "UP": "",  # NYSE Arca
    "SM": ".MC",  # Bolsa de Madrid
    "BB": ".BR",  # Euronext Brussels
    "PL": ".LS",  # Euronext Lisbon
    "AV": ".VI",  # Wiener Börse
    "FH": ".HE",  # Nasdaq Helsinki
    "SS": ".ST",  # Nasdaq Stockholm
    "DC": ".CO",  # Nasdaq Copenhagen
    "NO": ".OL",  # Oslo Børs
    "CT": ".TO",  # Toronto Stock Exchange
    "JT": ".T",  # Tokyo Stock Exchange
}

#: Country of an ISIN (its first two letters) → the OpenFIGI codes of the
#: exchanges of that country, best first. A single stock is priced on its home
#: exchange when it is listed there.
HOME_EXCHANGES: dict[str, tuple[str, ...]] = {
    "US": ("US", "UN", "UW", "UA", "UP"),
    "IT": ("IM",),
    "DE": ("GY", "GR"),
    "FR": ("FP",),
    "NL": ("NA",),
    "GB": ("LN",),
    "CH": ("SW", "SE"),
    "ES": ("SM",),
    "BE": ("BB",),
    "PT": ("PL",),
    "AT": ("AV",),
    "FI": ("FH",),
    "SE": ("SS",),
    "DK": ("DC",),
    "NO": ("NO",),
    "CA": ("CT",),
    "JP": ("JT",),
}

#: US exchanges a stock of another country may trade on (an ADR, a dual
#: listing). The consolidated code ``US`` is not among them: for a foreign
#: stock it names an over-the-counter quote (Eni ``EIPAF``, Nestlé ``NSRGF``).
US_EXCHANGES: tuple[str, ...] = ("UN", "UW", "UA", "UP")

#: Exchanges whose share classes OpenFIGI glues to the symbol (``ERICB``)
#: while Yahoo separates them (``ERIC-B.ST``).
_CLASS_GLUED = frozenset({"SS", "DC", "FH", "NO"})
#: The share class at the end of an OpenFIGI name: ``ERICSSON LM-B SHS``.
_CLASS_IN_NAME = re.compile(r"-([A-Z])(?:\s+SHS)?\s*$")

#: Yahoo suffix → quote currency, for exchanges where every listing trades in
#: one currency (no suffix = a US listing, USD). A fallback: the currency
#: Yahoo declares for the listing comes first. London (``.L``) is not here:
#: it lists in USD, GBP and pence (GBp) alike.
SUFFIX_CURRENCY: dict[str, str] = {
    "": "USD",
    "MI": "EUR",
    "DE": "EUR",
    "F": "EUR",
    "PA": "EUR",
    "AS": "EUR",
    "BR": "EUR",
    "LS": "EUR",
    "MC": "EUR",
    "VI": "EUR",
    "IR": "EUR",
    "HE": "EUR",
    "SW": "CHF",
    "ST": "SEK",
    "CO": "DKK",
    "OL": "NOK",
    "TO": "CAD",
    "T": "JPY",
    "AX": "AUD",
}

#: Exchanges whose tickers are retried on Xetra with the same symbol
#: (legacy ``_alternative_yahoo``: ``X.MI`` → ``X.DE``).
_SAME_SYMBOL_FALLBACK: dict[str, str] = {".MI": ".DE"}


def suffix_of(ticker: str) -> str:
    """``"EUNL.DE"`` → ``"DE"``; ``"SPY"`` → ``""``."""
    return ticker.rsplit(".", 1)[1].upper() if "." in ticker else ""


def suffix_currency(ticker: str) -> str | None:
    """Quote currency from the ticker suffix; ``None`` when the suffix does not
    tell (London, an exchange not in :data:`SUFFIX_CURRENCY`)."""
    return SUFFIX_CURRENCY.get(suffix_of(ticker))


def exchange_suffix(exchange_code: str) -> str | None:
    """Yahoo suffix for an OpenFIGI exchange code, ``None`` if unknown."""
    return EXCHANGE_CODE_TO_SUFFIX.get(exchange_code.upper())


def yahoo_symbol(symbol: str, exchange_code: str, name: str = "") -> str | None:
    """The Yahoo ticker of an OpenFIGI listing; ``None`` when the exchange is unknown.

    OpenFIGI writes a share class after a slash (``BRK/B``, Yahoo ``BRK-B``),
    ends some London symbols with one (``BP/``, Yahoo ``BP.L``) and, on the
    Nordic exchanges, glues the class to the symbol: ``ERICB`` is
    ``ERIC-B.ST``. The class is split only when the listing's name ends with
    it (``ERICSSON LM-B SHS``): ``SAND`` (Sandvik) has no class.
    """
    suffix = exchange_suffix(exchange_code)
    if suffix is None:
        return None
    base = symbol.strip().rstrip("/").replace("/", "-")
    if exchange_code.upper() in _CLASS_GLUED and "-" not in base:
        match = _CLASS_IN_NAME.search(name.upper())
        if match and len(base) > 1 and base.endswith(match.group(1)):
            base = f"{base[:-1]}-{base[-1]}"
    return base + suffix


def alternatives(
    ticker: str, configured: list[str] | None = None, *, same_symbol: bool = True
) -> list[str]:
    """Alternative Yahoo symbols to try when ``ticker`` has no data: the
    configured ones first, then, with ``same_symbol``, the same symbol on the
    fallback exchange (right for an ETF, whose letters are its own on every
    exchange; not for a stock, whose letters elsewhere may be another company)."""
    alt = list(configured or [])
    if not same_symbol:
        return alt
    for src, dst in _SAME_SYMBOL_FALLBACK.items():
        if ticker.endswith(src):
            candidate = ticker[: -len(src)] + dst
            if candidate not in alt:
                alt.append(candidate)
    return alt
