"""The exact service-level quantile of lead-time demand for a slow mover.

PURE: no database, no clock, no randomness.

For a material with few demand events in its lead time the usual normal approximation (``z x sqrt(variance)`` on top of the
mean) is not valid, and rounding it up can overshoot by a whole unit: 0.17 expected issues of 1 unit at 98% gives a raw ROP of
1.016, which rounds to 2 although 1 unit already covers 98.7% of lead times. Here the lead-time demand is modelled directly::

    N ~ Poisson(lambda)            demand events in the lead time
    D = size_1 + ... + size_N      each size ~ mean mu, standard deviation sigma
    P(D <= q) = P(N=0) + sum_n P(N=n) x P(sum of n sizes <= q)

The sum of ``n`` sizes is taken as normal with mean ``n x mu`` and standard deviation ``sigma x sqrt(n)``; with ``sigma = 0``
(steady sizes) it is exact. The answer is the smallest whole ``q`` whose probability reaches the service level.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

_EPS = 1e-9


@dataclass(frozen=True)
class TailQuantile:
    quantile: int
    """The smallest whole quantity whose probability of covering lead-time demand reaches the service level."""
    probability: float
    """That probability."""
    events: int
    """``k``: the smallest event count whose Poisson probability reaches the service level (the count the quantile is built on)."""
    events_probability: float


def _normal_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _poisson_pmf(lam: float, limit: int) -> list[float]:
    """``P(N = n)`` for n = 0 .. limit, built by recurrence (no factorial overflow)."""
    pmf = [math.exp(-lam)]
    for n in range(1, limit + 1):
        pmf.append(pmf[-1] * lam / n)
    return pmf


def lead_time_demand_probability(q: float, lam: float, mu: float, sigma: float, pmf: list[float]) -> float:
    """``P(D <= q)`` for the compound Poisson."""
    total = pmf[0]
    for n in range(1, len(pmf)):
        weight = pmf[n]
        if sigma > 0:
            total += weight * _normal_cdf((q - n * mu) / (sigma * math.sqrt(n)))
        elif n * mu <= q + _EPS:
            total += weight
    return min(total, 1.0)


def exact_quantile(service_level: float, lam: float, mu: float, sigma: float = 0.0) -> TailQuantile:
    """The service-level quantile of lead-time demand. ``lam`` > 0, ``mu`` > 0, ``sigma`` >= 0, level strictly inside (0, 1)."""
    if not 0 < service_level < 1:
        raise ValueError(f"service level must lie strictly between 0 and 1, got {service_level}")
    if lam <= 0 or mu <= 0 or sigma < 0:
        raise ValueError("lambda and mu must be positive and sigma not negative")
    # Enough events that what is left over is below 1e-12 of the probability.
    limit = 5
    while True:
        pmf = _poisson_pmf(lam, limit)
        if 1.0 - sum(pmf) < 1e-12 or limit >= 400:
            break
        limit += 5

    cumulative, events = 0.0, limit
    for n, weight in enumerate(pmf):
        cumulative += weight
        if cumulative >= service_level - _EPS:
            events = n
            break
    events_probability = sum(pmf[: events + 1])

    # q is searched over whole quantities; the bound is far past any quantile that matters.
    ceiling = math.ceil(lam * mu + 12 * math.sqrt(lam * (sigma * sigma + mu * mu)) + (limit + 1) * mu)
    q = 0
    while q <= ceiling:
        probability = lead_time_demand_probability(q, lam, mu, sigma, pmf)
        if probability >= service_level - _EPS:
            return TailQuantile(q, probability, events, events_probability)
        q += 1
    return TailQuantile(ceiling, probability, events, events_probability)  # pragma: no cover - unreachable by construction
