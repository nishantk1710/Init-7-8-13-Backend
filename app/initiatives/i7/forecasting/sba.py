"""Syntetos-Boylan Approximation -- baseline for INTERMITTENT and LUMPY demand.

Formula Reference, Stage 5 Path B, Step B1. After each non-zero demand at time
``t``::

    p_t = alpha * q_t + (1 - alpha) * p_(t-1)     smoothed interval
    z_t = alpha * d_t + (1 - alpha) * z_(t-1)     smoothed demand size

    y_SBA = (1 - alpha/2) * z_final / p_final

where ``q_t`` is the number of periods since the previous non-zero demand and
``d_t`` the quantity. The ``(1 - alpha/2)`` factor is Syntetos and Boylan's
correction for Croston's documented positive bias -- it is the whole point of the
method and is never omitted.

**Updates happen only on demand events.** Zero months are not skipped -- they
lengthen ``q_t``, which is how the inter-arrival interval grows for a material
that has gone quiet. Updating on every period instead would collapse the method
back toward a plain moving average and lose the intermittency signal entirely.

Approved alpha range is 0.05-0.20 (Formula Reference), tuned by backtesting.
"""

from decimal import Decimal

from app.initiatives.i7.forecasting.series import PreparedSeries
from app.initiatives.i7.forecasting.types import (
    MODEL_VERSIONS,
    ForecastResult,
    ModelName,
    ModelStatus,
)

MINIMUM_DEMAND_EVENTS = 2
"""Two events. The first initialises ``z`` and ``p``; an interval cannot be
measured until a second arrives."""

ALPHA_GRID: tuple[Decimal, ...] = (
    Decimal("0.05"),
    Decimal("0.10"),
    Decimal("0.15"),
    Decimal("0.20"),
)
"""The documented 0.05-0.20 range. Deliberately not widened: the Formula
Reference states the range, and a broader grid would be an unapproved change to
a business-tuned parameter."""


def states(values: list[Decimal], alpha: Decimal) -> list[tuple[Decimal, Decimal, int] | None]:
    """The SBA state ``(z, p, events)`` after each period: ``states[t]`` has seen ``values[:t + 1]``.

    ``None`` until a second demand event has arrived (an interval cannot be measured from one). The one place the
    recurrence is written: :func:`smooth` is its last entry and :func:`one_step_forecasts` its shifted copy.

    Updates happen only on demand events; zero months lengthen the gap ``q`` since the last one. The first event
    initialises the size to its quantity and the interval to its position in the series.
    """
    out: list[tuple[Decimal, Decimal, int] | None] = []
    gap = 0
    events = 0
    smoothed_size = Decimal(0)
    smoothed_interval = Decimal(0)
    for value in values:
        gap += 1
        if value > 0:
            if events == 0:
                smoothed_size, smoothed_interval = value, Decimal(gap)
            else:
                smoothed_interval = alpha * Decimal(gap) + (Decimal(1) - alpha) * smoothed_interval
                smoothed_size = alpha * value + (Decimal(1) - alpha) * smoothed_size
            events += 1
            gap = 0
        out.append((smoothed_size, smoothed_interval, events) if events >= MINIMUM_DEMAND_EVENTS else None)
    return out


def smooth(values: list[Decimal], alpha: Decimal) -> tuple[Decimal, Decimal, int] | None:
    """Run the SBA recurrence.

    Returns ``(z_final, p_final, event_count)``, or ``None`` when there are too
    few demand events to estimate an interval.
    """
    return states(values, alpha)[-1] if values else None


def rate_of(state: tuple[Decimal, Decimal, int], alpha: Decimal) -> Decimal:
    """``(1 - alpha / 2) x z / p``: the per-period rate for a state, with the Syntetos-Boylan correction."""
    size, interval, _ = state
    return (Decimal(1) - alpha / Decimal(2)) * size / interval


def one_step_forecasts(values: list[Decimal], alpha: Decimal) -> list[Decimal | None]:
    """The rate forecast BEFORE each period, from the periods before it.

    ``result[t]`` predicts ``values[t]`` from ``values[:t]``: ``None`` until two demand events have been seen. The same
    length as ``values``.
    """
    fitted = states(values, alpha)
    return [None, *(rate_of(state, alpha) if state else None for state in fitted[:-1])] if values else []


def _in_sample_error(values: list[Decimal], alpha: Decimal) -> Decimal | None:
    """Absolute error of an alpha's per-period rate against observed demand.

    SBA predicts a rate rather than a point, so the comparison is against mean
    demand per period over the same window -- the quantity the rate is meant to
    reproduce.
    """
    fitted = smooth(values, alpha)
    if fitted is None:
        return None
    size, interval, _ = fitted
    if interval == 0:
        return None
    rate = rate_of(fitted, alpha)
    observed = sum(values, Decimal(0)) / Decimal(len(values))
    return abs(rate - observed)


def select_alpha(values: list[Decimal], grid: tuple[Decimal, ...] = ALPHA_GRID) -> Decimal:
    """Choose alpha within the approved range. Ties break toward the smaller."""
    best_alpha = grid[0]
    best_error: Decimal | None = None
    for alpha in grid:
        error = _in_sample_error(values, alpha)
        if error is None:
            continue
        if best_error is None or error < best_error:
            best_alpha, best_error = alpha, error
    return best_alpha


def forecast(
    series: PreparedSeries, horizon_months: int, alpha: Decimal | None = None
) -> ForecastResult:
    """Forecast a demand rate in units per month."""
    version = MODEL_VERSIONS[ModelName.SBA]

    if series.non_zero_count == 0:
        return ForecastResult(
            model=ModelName.SBA,
            model_version=version,
            status=ModelStatus.NO_NON_ZERO_DEMAND,
            detail="no demand events in the series",
        )

    values = series.values
    chosen = alpha if alpha is not None else select_alpha(values)
    fitted = smooth(values, chosen)

    if fitted is None:
        return ForecastResult(
            model=ModelName.SBA,
            model_version=version,
            status=ModelStatus.INSUFFICIENT_NON_ZERO_OBSERVATIONS,
            detail=f"{series.non_zero_count} demand event(s), need {MINIMUM_DEMAND_EVENTS}",
        )

    size, interval, events = fitted
    if interval <= 0:
        # Unreachable: an interval is at least one period. Guarded because the
        # division below would otherwise be the failure point.
        return ForecastResult(
            model=ModelName.SBA,
            model_version=version,
            status=ModelStatus.MODEL_FIT_FAILURE,
            detail="smoothed interval collapsed to zero",
        )

    rate = rate_of(fitted, chosen)

    return ForecastResult(
        model=ModelName.SBA,
        model_version=version,
        status=ModelStatus.SUCCESS,
        rate=max(rate, Decimal(0)),
        unit=series.unit,
        training_start=series.periods[0],
        training_end=series.periods[-1],
        horizon_months=horizon_months,
        parameters=(
            ("alpha", str(chosen)),
            ("p_final", str(interval)),
            ("z_final", str(size)),
            ("demand_events", str(events)),
        ),
    )
