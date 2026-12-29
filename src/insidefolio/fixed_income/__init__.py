"""Bond cash flows, yield to maturity and modified duration.

Pure functions taking an explicit ``as_of: date``;
none of them read the clock.
"""

from __future__ import annotations

from insidefolio.fixed_income.cashflows import add_months, cash_flows
from insidefolio.fixed_income.duration import modified_duration, price_change_for_shock
from insidefolio.fixed_income.horizon import rate_between, years_to_maturity
from insidefolio.fixed_income.settlement import settlement_date, target_holidays
from insidefolio.fixed_income.ytm import solve_ytm, yield_to_maturity

__all__ = [
    "add_months",
    "cash_flows",
    "modified_duration",
    "price_change_for_shock",
    "rate_between",
    "settlement_date",
    "solve_ytm",
    "target_holidays",
    "years_to_maturity",
    "yield_to_maturity",
]
