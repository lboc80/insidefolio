"""Covariance estimation shared by every analysis that needs it: Ledoit-Wolf
shrinkage, on the estimation-frequency panel (weekly by default — see
``prices.panel.estimation_panel``, which exists precisely because European and
US closes are asynchronous on daily bars).
"""

from __future__ import annotations

from collections.abc import Collection

import pandas as pd
from pypfopt import risk_models

__all__ = ["ledoit_wolf"]


def ledoit_wolf(
    prices: pd.DataFrame, frequency: int, unshrunk: Collection[str] = ()
) -> pd.DataFrame:
    """Ledoit-Wolf shrunk covariance of ``prices`` at ``frequency`` periods/year.

    The shrinkage pulls every variance towards the average one. That suits
    funds of similar risk, not a money-market fund next to equity funds: 0.3 %
    a year becomes about 3 %. The columns named in ``unshrunk`` keep their
    sample variance and leave the average of the others alone. Their
    covariances with the others are scaled by the same factor as every
    off-diagonal term, which keeps the matrix positive semi-definite.
    """
    own = [t for t in prices.columns if t in unshrunk]
    others = [t for t in prices.columns if t not in unshrunk]
    if not own or not others:
        own, others = [], list(prices.columns)
    estimator = risk_models.CovarianceShrinkage(prices[others], frequency=frequency)
    shrunk: pd.DataFrame = estimator.ledoit_wolf()
    if not own:
        return shrunk
    returns = prices.pct_change().dropna(how="all").fillna(0.0)
    sample = returns.cov(ddof=0) * frequency  # as Ledoit-Wolf measures it
    result: pd.DataFrame = sample * (1.0 - estimator.delta)
    result.loc[own, own] = sample.loc[own, own]
    result.loc[others, others] = shrunk
    return result
