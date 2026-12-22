"""The exact service-level quantile of lead-time demand (``oar/sizing/tail.py``), checked against SciPy's Poisson."""

import math

import pytest
from scipy.stats import poisson

from app.initiatives.i7.oar.sizing.tail import exact_quantile, lead_time_demand_probability


def test_the_pump_liner_by_hand():
    """lambda = 0.169733: P(N<=0) = 0.84392, P(N<=1) = 0.98713, P(N<=2) = 0.99934. At 98% one event covers it."""
    result = exact_quantile(0.98, 0.169733, 1.0, 0.0)
    assert (result.quantile, result.events) == (1, 1)
    assert result.probability == pytest.approx(0.98713, abs=1e-5)
    assert exact_quantile(0.99, 0.169733, 1.0, 0.0).quantile == 2  # 0.98713 is below 0.99 -> needs the second event
    assert exact_quantile(0.999, 0.169733, 1.0, 0.0).quantile == 2  # 0.99934 reaches it
    assert exact_quantile(0.9995, 0.169733, 1.0, 0.0).quantile == 3


@pytest.mark.parametrize("lam", [0.05, 0.17, 0.5, 0.9, 2.5, 7.0])
@pytest.mark.parametrize("level", [0.5, 0.85, 0.9, 0.95, 0.98, 0.999])
@pytest.mark.parametrize("size", [1.0, 4.0])
def test_with_steady_sizes_it_is_the_poisson_quantile_times_the_size(lam, level, size):
    """sigma = 0: P(D <= q) = P(N <= floor(q / size)), so the answer is size x (the smallest k with P(N <= k) >= level), rounded up."""
    k = int(poisson.ppf(level, lam))
    if poisson.cdf(k - 1, lam) >= level - 1e-9:  # ppf can land one high on a boundary
        k -= 1
    expected = math.ceil(k * size)
    assert exact_quantile(level, lam, size, 0.0).quantile == expected


def test_it_is_the_smallest_whole_quantity_that_reaches_the_level():
    for lam, mu, sigma, level in [(0.49277, 10, 4, 0.9), (0.8, 3, 1, 0.95), (0.3, 12, 6, 0.98)]:
        result = exact_quantile(level, lam, mu, sigma)
        pmf = [math.exp(-lam)]
        for n in range(1, 60):
            pmf.append(pmf[-1] * lam / n)
        assert lead_time_demand_probability(result.quantile, lam, mu, sigma, pmf) >= level - 1e-9
        assert lead_time_demand_probability(result.quantile - 1, lam, mu, sigma, pmf) < level


def test_the_intermittent_example_by_hand():
    """lambda 0.49277, sizes N(10, 4): P(D<=16) = 0.9100, P(D<=15) = 0.8945 -> 16 at 90%."""
    result = exact_quantile(0.90, 0.49277266754270693, 10, 4)
    assert result.quantile == 16 and result.probability == pytest.approx(0.9099, abs=1e-4)


def test_spread_in_the_sizes_raises_the_quantile():
    assert exact_quantile(0.95, 0.5, 10, 6).quantile > exact_quantile(0.95, 0.5, 10, 0).quantile


@pytest.mark.parametrize("bad", [dict(service_level=0.0), dict(service_level=1.0), dict(lam=0.0), dict(mu=0.0), dict(sigma=-1.0)])
def test_invalid_inputs_are_refused(bad):
    args = dict(service_level=0.9, lam=0.5, mu=1.0, sigma=0.0)
    args.update(bad)
    with pytest.raises(ValueError):
        exact_quantile(**args)
