"""ISIN → price ticker resolution.

Positions are keyed by ISIN (§4.1 of the architecture); the Yahoo-style
ticker is a resolved attribute. :class:`IsinResolver` answers in this order:

1. explicit overrides from the configuration (``instruments.<ISIN>.ticker``),
   which never trigger a request;
2. a local JSON cache (``sources.openfigi.cache_file``);
3. the OpenFIGI mapping API (``POST https://api.openfigi.com/v3/mapping``),
   choosing the listing on the most preferred exchange and translating the
   OpenFIGI exchange code into the Yahoo suffix with
   :mod:`portfolio_xray.instruments.exchanges`.

A bond has no price ticker: its OpenFIGI description (issuer, coupon,
maturity) is kept in :attr:`IsinResolver.bonds` instead, and cached with the
tickers.

With the ticker the resolver keeps what OpenFIGI says the instrument is
(:attr:`IsinResolver.security_types`: a fund, or a single stock of one of the
kinds in :data:`~portfolio_xray.config.models.STOCK_SECURITY_TYPES`) and, for
a stock, its other listings (:attr:`IsinResolver.alternatives`). A stock is
priced on the exchange of its own country when it is listed there, then on a
US exchange, then in the order of the preferred exchanges; a fund only in that
order. A cache entry written before the type was kept (a bare ticker) is
asked again; if OpenFIGI does not answer, the cached ticker is used.

A ``security_type`` in the configuration decides, before the listing is
chosen, whether an ISIN follows the rules of stocks or of funds. An entry
cached under the other rules is asked again in the same way.

The optional OpenFIGI API key is read from the environment variable named by
``sources.openfigi.api_key_env``; it is sent as a request header and never
stored, logged or written to disk. Problems are recorded in a
:class:`~portfolio_xray.diagnostics.Diagnostics` rather than printed.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

import requests

from portfolio_xray.config.models import (
    STOCK_SECURITY_TYPES,
    AppConfig,
    OpenFigiConfig,
    SecurityType,
)
from portfolio_xray.diagnostics import Diagnostics
from portfolio_xray.instruments import exchanges
from portfolio_xray.instruments.bonds import has_bond_shape

__all__ = [
    "API_KEY_HEADER",
    "DEFAULT_PREFERRED_EXCHANGES",
    "MAX_JOBS_WITHOUT_KEY",
    "MAX_JOBS_WITH_KEY",
    "OPENFIGI_MAPPING_URL",
    "IsinResolver",
    "overrides_from_config",
    "types_from_config",
]

OPENFIGI_MAPPING_URL = "https://api.openfigi.com/v3/mapping"
API_KEY_HEADER = "X-OPENFIGI-APIKEY"
REQUEST_TIMEOUT_SECONDS = 30
#: OpenFIGI accepts at most this many jobs per request without an API key.
MAX_JOBS_WITHOUT_KEY = 10
#: ... and this many with one.
MAX_JOBS_WITH_KEY = 100
#: OpenFIGI market sectors whose entries may describe a bond.
_BOND_SECTORS = {"Govt", "Corp", "Muni", "Mtge"}
#: Marks a cached value as a bond description rather than a ticker.
_BOND_PREFIX = "bond:"
#: OpenFIGI ``securityType2`` → security type (see ``InstrumentConfig.security_type``).
_SECURITY_TYPES: dict[str, SecurityType] = {
    "Common Stock": "common_stock",
    "Preference": "preferred",
    "Depositary Receipt": "adr",
    "REIT": "reit",
    "Mutual Fund": "fund",
}
#: At most this many other listings are kept for a stock.
_MAX_ALTERNATIVES = 4
#: Exchange codes in order of preference when an ISIN is listed on several.
DEFAULT_PREFERRED_EXCHANGES: tuple[str, ...] = (
    "IM",
    "GY",
    "GR",
    "NA",
    "FP",
    "LN",
    "SW",
    "US",
    "UN",
    "UW",
    "UP",
)


def overrides_from_config(app_config: AppConfig) -> dict[str, str]:
    """ISIN → ticker for every instrument with an explicit ``ticker``."""
    return {
        isin: instrument.ticker
        for isin, instrument in app_config.instruments.items()
        if instrument.ticker
    }


def types_from_config(app_config: AppConfig) -> dict[str, SecurityType]:
    """ISIN → security type for every instrument with an explicit ``security_type``."""
    return {
        isin: instrument.security_type
        for isin, instrument in app_config.instruments.items()
        if instrument.security_type is not None
    }


class IsinResolver:
    """Resolve ISINs to Yahoo-style tickers (overrides → cache → OpenFIGI)."""

    def __init__(
        self,
        config: OpenFigiConfig,
        overrides: Mapping[str, str] | None = None,
        cache_file: Path | None = None,
        diagnostics: Diagnostics | None = None,
        preferred_exchanges: Sequence[str] = DEFAULT_PREFERRED_EXCHANGES,
        environ: Mapping[str, str] | None = None,
        post: Callable[..., requests.Response] | None = None,
        types: Mapping[str, SecurityType] | None = None,
    ) -> None:
        self._config = config
        self._types: dict[str, SecurityType] = dict(types or {})
        self._overrides: dict[str, str] = dict(overrides or {})
        if cache_file is not None:
            self._cache_file: Path | None = cache_file
        else:
            self._cache_file = Path(config.cache_file) if config.cache_file else None
        self.diagnostics: Diagnostics = diagnostics if diagnostics is not None else Diagnostics()
        self._rank: dict[str, int] = {}
        for code in preferred_exchanges:
            self._rank.setdefault(code.upper(), len(self._rank))
        self._environ: Mapping[str, str] = environ if environ is not None else os.environ
        self._post = post
        self._cache: dict[str, str | dict[str, Any]] = {}
        self._cache_loaded = False
        self.bonds: dict[str, str] = {}
        """ISIN → OpenFIGI description of the ISINs found to be bonds."""
        self.security_types: dict[str, SecurityType | None] = {}
        """ISIN → security type OpenFIGI gives the ISINs resolved from the
        cache or by it (``None`` when it does not say it with certainty);
        a configured type is not repeated here."""
        self.alternatives: dict[str, list[str]] = {}
        """ISIN → other Yahoo listings of a stock, best first."""
        self.unknown_types: dict[str, list[str]] = {}
        """ISIN → the types OpenFIGI gave, when they are not one known type
        (an unmapped type, or listings that disagree)."""

    # ---------------------------------------------------------------- public
    @property
    def cache_file(self) -> Path | None:
        return self._cache_file

    def resolve(self, isin: str) -> str | None:
        """Ticker for ``isin`` or ``None`` (with a diagnostic explaining why)."""
        return self.resolve_many([isin])[isin]

    def resolve_many(self, isins: Iterable[str]) -> dict[str, str | None]:
        """Resolve several ISINs, querying OpenFIGI in batches for the ones
        neither overridden nor cached. Every requested ISIN is a key of the
        result."""
        result: dict[str, str | None] = {}
        pending: list[str] = []
        queued: set[str] = set()
        untyped: dict[str, str] = {}
        other_rules: set[str] = set()
        for isin in isins:
            if isin in result or isin in queued:
                continue
            override = self._overrides.get(isin)
            if override is not None:
                result[isin] = override
                continue
            cached = self._load_cache().get(isin)
            if isinstance(cached, str) and cached.startswith(_BOND_PREFIX):
                self.bonds[isin] = cached.removeprefix(_BOND_PREFIX)
                result[isin] = None
                continue
            if isinstance(cached, dict):
                self.security_types[isin] = cached.get("type")
                if cached.get("openfigi_types"):
                    self.unknown_types[isin] = list(cached["openfigi_types"])
                stock = self._is_stock(isin, cached.get("type"))
                chosen_as = cached.get("configured_type") or cached.get("type")
                same_rules = stock == (chosen_as in STOCK_SECURITY_TYPES)
                if stock and same_rules and cached.get("alternatives"):
                    self.alternatives[isin] = list(cached["alternatives"])
                if same_rules or not self._config.enabled:
                    result[isin] = cached["ticker"]
                    continue
                other_rules.add(isin)
                cached = cached["ticker"]
            if not self._config.enabled:
                result[isin] = cached
                if cached is None:
                    self.diagnostics.info(
                        "resolver_disabled",
                        f"ISIN {isin} has no ticker and OpenFIGI resolution is disabled",
                        isin=isin,
                    )
                continue
            if cached is not None:
                untyped[isin] = cached
                if isin in self._types:
                    other_rules.add(isin)  # which rules chose it is not known
            pending.append(isin)
            queued.add(isin)

        if pending:
            api_key = self._environ.get(self._config.api_key_env) or None
            batch_size = MAX_JOBS_WITH_KEY if api_key else MAX_JOBS_WITHOUT_KEY
            resolved: dict[str, str | dict[str, Any]] = {}
            for start in range(0, len(pending), batch_size):
                chunk = pending[start : start + batch_size]
                answers, answered = self._query(chunk, api_key)
                for isin in chunk:
                    ticker = answers.get(isin)
                    if ticker is None and isin in untyped:
                        # the ticker cached before the type was kept, or under
                        # other rules, still stands
                        ticker = untyped[isin]
                        if not answered or isin in other_rules:
                            result[isin] = ticker
                            continue
                    result[isin] = ticker
                    if ticker is not None:
                        resolved[isin] = self._entry(isin, ticker)
                    elif isin in self.bonds:
                        resolved[isin] = _BOND_PREFIX + self.bonds[isin]
            if resolved:
                self._store(resolved)
        return result

    def _entry(self, isin: str, ticker: str) -> dict[str, Any]:
        """The cache entry of a resolved ISIN."""
        entry: dict[str, Any] = {"ticker": ticker, "type": self.security_types.get(isin)}
        if isin in self._types:
            entry["configured_type"] = self._types[isin]
        if self.alternatives.get(isin):
            entry["alternatives"] = self.alternatives[isin]
        if self.unknown_types.get(isin):
            entry["openfigi_types"] = self.unknown_types[isin]
        return entry

    def _is_stock(self, isin: str, openfigi_type: SecurityType | None) -> bool:
        """Whether ``isin`` follows the rules of stocks: the configured type
        decides, else the one OpenFIGI gives."""
        return self._types.get(isin, openfigi_type) in STOCK_SECURITY_TYPES

    def search_government_bonds(self, issuer: str, first: date, last: date) -> list[str]:
        """Descriptions of ``issuer``'s government bonds maturing in the window."""
        if not self._config.enabled:
            return []
        job = {
            "idType": "BASE_TICKER",
            "idValue": issuer,
            "securityType2": "Govt",
            "maturity": [first.isoformat(), last.isoformat()],
        }
        api_key = self._environ.get(self._config.api_key_env) or None
        payload = self._post_jobs([job], api_key, [])
        if payload is None or not isinstance(payload[0], dict):
            return []
        entries = payload[0].get("data") or []
        return sorted({str(e["ticker"]) for e in entries if isinstance(e, dict) and "ticker" in e})

    def remember_bond(self, isin: str, description: str) -> None:
        """Record a bond found by other means than its ISIN."""
        self.bonds[isin] = description
        self._store({isin: _BOND_PREFIX + description})

    # --------------------------------------------------------------- OpenFIGI
    def _query(
        self, isins: Sequence[str], api_key: str | None
    ) -> tuple[dict[str, str | None], bool]:
        """One mapping request for at most a batch of ISINs: the tickers, and
        whether OpenFIGI answered at all."""
        jobs = [{"idType": "ID_ISIN", "idValue": isin} for isin in isins]
        payload = self._post_jobs(jobs, api_key, isins)
        if payload is None:
            return dict.fromkeys(isins), False
        pairs = zip(isins, payload, strict=True)
        return {isin: self._select(isin, item) for isin, item in pairs}, True

    def _post_jobs(
        self, jobs: list[dict[str, Any]], api_key: str | None, isins: Sequence[str]
    ) -> list[Any] | None:
        """One answer per job, or ``None`` with a diagnostic when the request fails."""
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers[API_KEY_HEADER] = api_key
        post = self._post if self._post is not None else requests.post

        try:
            response = post(
                OPENFIGI_MAPPING_URL,
                json=jobs,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            self._error(f"OpenFIGI request failed: {self._redact(exc, api_key)}", isins)
            return None

        status = getattr(response, "status_code", None)
        if status != 200:
            if status == 429:
                message = "OpenFIGI rate limit reached (HTTP 429); not retried"
            else:
                message = f"OpenFIGI answered HTTP {status}"
            self._error(message, isins, status=status)
            return None

        try:
            payload = response.json()
        except Exception as exc:
            self._error(f"OpenFIGI answer is not JSON: {self._redact(exc, api_key)}", isins)
            return None
        if not isinstance(payload, list) or len(payload) != len(jobs):
            self._error(
                f"OpenFIGI answer is malformed: expected a list of {len(jobs)} items",
                isins,
            )
            return None
        return payload

    def _select(self, isin: str, item: object) -> str | None:
        """Pick the ticker from one response item, or ``None`` with a diagnostic."""
        if not isinstance(item, dict):
            self._error(f"OpenFIGI item for {isin} is malformed", [isin])
            return None
        data = item.get("data")
        if not isinstance(data, list) or not data:
            reason = item.get("error") or item.get("warning") or "no data"
            self.diagnostics.warn(
                "resolver_unresolved",
                f"ISIN {isin} not resolved by OpenFIGI: {reason}",
                isin=isin,
                exchange_codes=[],
            )
            return None

        for entry in data:
            if isinstance(entry, dict) and entry.get("marketSector") in _BOND_SECTORS:
                description = entry.get("ticker")
                if isinstance(description, str) and has_bond_shape(description):
                    self.bonds[isin] = description
                    return None

        kinds = _types_seen(data)
        security_type = _SECURITY_TYPES.get(kinds[0]) if len(kinds) == 1 else None
        stock = self._is_stock(isin, security_type)
        rank = self._stock_rank(isin) if stock else self._rank
        seen: list[str] = []
        candidates: list[tuple[int, int, str]] = []
        for order, entry in enumerate(data):
            if not isinstance(entry, dict):
                continue
            code = entry.get("exchCode")
            symbol = entry.get("ticker")
            if not isinstance(code, str) or not isinstance(symbol, str) or not symbol:
                continue
            seen.append(code)
            position = rank.get(code.upper())
            if position is None:
                continue
            if stock:
                name = entry.get("name")
                ticker = exchanges.yahoo_symbol(symbol, code, name if isinstance(name, str) else "")
            else:
                suffix = exchanges.exchange_suffix(code)
                ticker = None if suffix is None else symbol + suffix
            if ticker is not None:
                candidates.append((position, order, ticker))
        if not candidates:
            self.diagnostics.warn(
                "resolver_unresolved",
                f"ISIN {isin} is listed on {', '.join(seen) or 'no'} exchange(s), "
                "none of them preferred with a known Yahoo suffix",
                isin=isin,
                exchange_codes=seen,
            )
            return None
        ordered = [ticker for _, _, ticker in sorted(candidates)]
        best = ordered[0]
        self.security_types[isin] = security_type
        self.unknown_types.pop(isin, None)
        if security_type is None and kinds:
            self.unknown_types[isin] = kinds
        if stock:
            others = list(dict.fromkeys(t for t in ordered if t != best))
            if others:
                self.alternatives[isin] = others[:_MAX_ALTERNATIVES]
        return best

    def _stock_rank(self, isin: str) -> dict[str, int]:
        """Exchange preference for a stock: its home exchanges, then the US
        ones, then the preferred exchanges."""
        rank: dict[str, int] = {}
        home = exchanges.HOME_EXCHANGES.get(isin[:2], ())
        for code in (*home, *exchanges.US_EXCHANGES, *self._rank):
            rank.setdefault(code.upper(), len(rank))
        return rank

    def _error(self, message: str, isins: Sequence[str], **context: Any) -> None:
        self.diagnostics.warn("resolver_error", message, isins=list(isins), **context)

    @staticmethod
    def _redact(exc: BaseException, api_key: str | None) -> str:
        text = f"{type(exc).__name__}: {exc}"
        return text.replace(api_key, "***") if api_key else text

    # ------------------------------------------------------------------ cache
    def _load_cache(self) -> dict[str, str | dict[str, Any]]:
        if self._cache_loaded:
            return self._cache
        self._cache_loaded = True
        path = self._cache_file
        if path is None or not path.exists():
            return self._cache
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("expected a JSON object mapping ISIN to ticker")
        except (OSError, ValueError) as exc:
            self.diagnostics.warn(
                "resolver_cache_ignored",
                f"Ignoring unreadable ticker cache {path}: {exc}",
                path=str(path),
            )
            return self._cache
        # an entry that cannot be read is asked again; the others stand
        self._cache = {k: v for k, v in raw.items() if isinstance(k, str) and _readable_entry(v)}
        return self._cache

    def _store(self, resolved: Mapping[str, str | dict[str, Any]]) -> None:
        cache = self._load_cache()
        cache.update(resolved)
        path = self._cache_file
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(dict(sorted(cache.items())), fh, indent=2, sort_keys=True)
                    fh.write("\n")
                os.replace(tmp_name, path)
            except BaseException:
                Path(tmp_name).unlink(missing_ok=True)
                raise
        except OSError as exc:
            self.diagnostics.warn(
                "resolver_cache_write_failed",
                f"Could not write ticker cache {path}: {exc}",
                path=str(path),
            )


def _types_seen(data: Sequence[object]) -> list[str]:
    """The ``securityType2`` values of an ISIN's listings, sorted, once each.

    Only the equity listings count when there are any: an ETC can also come
    with a spot commodity line (``Comdty``), which says nothing about the
    product itself. The type is known when this is one value of the map.
    """
    entries = [e for e in data if isinstance(e, dict) and e.get("securityType2")]
    equity = [e for e in entries if e.get("marketSector") in (None, "Equity")]
    return sorted({str(e["securityType2"]) for e in equity or entries})


def _readable_entry(value: object) -> bool:
    """A cached value: a ticker or bond description written by an older
    version, or an entry with a ticker, a type and the other listings."""
    if isinstance(value, str):
        return bool(value)
    if not isinstance(value, dict) or not isinstance(value.get("ticker"), str):
        return False
    kinds = (value.get("type"), value.get("configured_type"))
    if any(kind is not None and kind not in _SECURITY_TYPES.values() for kind in kinds):
        return False
    return all(
        isinstance(listed, list) and all(isinstance(o, str) for o in listed)
        for listed in (value.get("alternatives", []), value.get("openfigi_types", []))
    )
