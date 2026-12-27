"""What a bond earns over a stretch of time: its yield to maturity until it is
repaid, then the risk-free rate.

A yield to maturity is an annual rate only while the bond lives. A bond
bought at 95 and repaid at 100 in two months yields about 35 % a year, but it
earns that for two months, not for the ten years of a projection: after
repayment the money earns the risk-free rate.
"""

from __future__ import annotations

from datetime import date

from portfolio_xray.config.models import BondConfig

__all__ = ["rate_between", "years_to_maturity"]

_DAYS_PER_YEAR = 365.25


def years_to_maturity(bond: BondConfig, settled: date) -> float:
    """Years from ``settled`` to the maturity of ``bond``, never negative."""
    return max(0.0, (bond.maturity - settled).days / _DAYS_PER_YEAR)


def rate_between(
    ytm: float | None, maturity_years: float, start: float, end: float, risk_free_rate: float
) -> float:
    """The annual rate a bond earns from ``start`` to ``end`` (years from
    settlement): ``ytm`` until ``maturity_years``, ``risk_free_rate`` after.

    A ``ytm`` of ``None`` (no yield could be computed) earns the risk-free
    rate throughout.
    """
    length = end - start
    if ytm is None or length <= 0:
        return risk_free_rate
    alive = min(max(maturity_years - start, 0.0), length)
    if alive >= length:
        return ytm
    if alive <= 0:
        return risk_free_rate
    growth = (1 + ytm) ** alive * (1 + risk_free_rate) ** (length - alive)
    return float(growth ** (1 / length) - 1)
