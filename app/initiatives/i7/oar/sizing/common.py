"""What the own-usage sizers (``oar_statistic``, ``oar_model``) share.

Section D (no or too little history), the inputs every value needs (service level, lead time), and Max with its flags
(A5). Written once so the two methods cannot disagree on any of it.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from statistics import median
from typing import Callable

from app.initiatives.i7.contracts import Criticality
from app.initiatives.i7.features.oar_window import HistoryTier
from app.initiatives.i7.inventory import service_level
from app.initiatives.i7.inventory.types import CalculationStatus
from app.initiatives.i7.oar.sizing.base import (
    SERVICE_LEVEL_UNSET,
    MaterialContext,
    SizingResult,
    SizingStatus,
)
from app.initiatives.i7.recommendations.types import INCOMPLETE_HISTORY_WINDOW, INSUFFICIENT_HISTORY

Maker = Callable[..., SizingResult]
"""``make(status, **fields)``: a result already carrying the method names and the inputs' provenance."""


def ceil_units(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def criticality_tier(raw: str | None) -> Criticality | None:
    """The stored tier as the policy's enum; ``None`` for absent or unrecognised text (never guessed into a tier)."""
    if raw is None:
        return None
    try:
        return Criticality(str(raw).strip().upper())
    except ValueError:
        return None


def history_outcome(context: MaterialContext, policy, make: Maker, trace: dict[str, str]) -> SizingResult | None:
    """Section D: the result for a material with no usable history, or ``None`` when it has some to size from.

    * MISSING_DATA, or no tier at all: not evaluable (fails closed).
    * NONE or TOO_NEW, whatever the criticality: not evaluable, ``INSUFFICIENT_HISTORY``. A critical part is treated like any other:
      there is no review step and no insurance minimum, and the part is re-evaluated automatically once its window has enough
      months. (``similarity`` is the method that can size such a part, from similar materials.)
    """
    tier = context.history_tier
    months = context.window_months
    if tier == HistoryTier.MISSING_DATA.value or tier is None:
        return make(
            SizingStatus.NOT_EVALUABLE,
            blocking_reason=INCOMPLETE_HISTORY_WINDOW,
            detail="the usage window cannot be vouched for (a month is missing or incomplete), so nothing is sized",
            trace=trace,
        )
    if tier not in (HistoryTier.NONE.value, HistoryTier.TOO_NEW.value):
        return None
    minimum = policy.history_gate.minimum_history_months
    why = (
        f"no usage in the last {months} months" if tier == HistoryTier.NONE.value
        else f"insufficient history – re-evaluated automatically once the window reaches {minimum} months"
    )
    return make(SizingStatus.NOT_EVALUABLE, blocking_reason=INSUFFICIENT_HISTORY, detail=why, trace=trace)


@dataclass(frozen=True)
class Inputs:
    """The service level and lead time a value is worked out with."""

    z: Decimal
    service_level: Decimal
    lead_time_months: Decimal
    sigma_lead_time_months: Decimal


@dataclass(frozen=True)
class Blocked:
    reason: str
    detail: str


def resolve_inputs(context: MaterialContext, policy, trace: dict[str, str]) -> Inputs | Blocked:
    """The service level (from the signed matrix, never defaulted) and the lead time in months."""
    level = service_level.resolve(policy.service_level, criticality_tier(context.criticality), None)
    if level.status is not CalculationStatus.SUCCESS:
        reason = (
            SERVICE_LEVEL_UNSET
            if level.status is CalculationStatus.NOT_EVALUABLE_SERVICE_LEVEL_UNSET
            else level.status.value
        )
        return Blocked(reason, level.detail or "no service level could be resolved")
    trace["service_level"] = str(level.service_level)
    trace["z_factor"] = str(level.z_factor)

    if context.lead_time_days is None or context.lead_time_days <= 0:
        return Blocked(
            CalculationStatus.NOT_EVALUABLE_LEAD_TIME.value,
            "no lead time from MARC PLIFZ, the median PO lead time or the policy default",
        )
    days_per_month = Decimal(str(policy.lead_time.days_per_month))
    sigma_days = context.sigma_lead_time_days
    if sigma_days is None:
        sigma_days = context.lead_time_days * Decimal(str(policy.lead_time.planned_delivery_variability_factor))
        trace["sigma_lead_time_source"] = "POLICY_FACTOR"
    lm, sigma_lm = context.lead_time_days / days_per_month, sigma_days / days_per_month
    trace["lead_time_days"] = str(context.lead_time_days)
    trace["lead_time_months"] = str(lm)
    trace["sigma_lead_time_months"] = str(sigma_lm)
    return Inputs(level.z_factor, level.service_level, lm, sigma_lm)


PEAK_MONTH_FACTOR = 2
"""A month is "unusually large" when it is at least this many times the MEDIAN month with demand (the median, so one big month cannot hide
itself). Display only: it decides whether the reason mentions it; no value is capped or changed."""


def peak_month_entries(context: MaterialContext) -> dict[str, str]:
    """The largest month of the usage window, for the trace: ``peak_month_qty``, ``peak_month`` (``YYYY-MM``) and ``peak_month_unusual``.

    Empty when the monthly series is not on the context. "Unusual" needs at least three months with demand and a peak at least
    ``PEAK_MONTH_FACTOR`` times the median of the months that had demand.
    """
    series = context.monthly_qty
    if not series:
        return {}
    peak = max(series)
    if peak <= 0:
        return {}
    entries = {"peak_month_qty": str(peak)}
    if context.window_start is not None:
        index = list(series).index(peak)
        month = context.window_start.year * 12 + context.window_start.month - 1 + index
        entries["peak_month"] = f"{month // 12}-{month % 12 + 1:02d}"
    with_demand = [value for value in series if value > 0]
    unusual = len(with_demand) >= 3 and peak >= PEAK_MONTH_FACTOR * median(with_demand)
    entries["peak_month_unusual"] = "true" if unusual else "false"
    return entries


def max_and_flags(
    context: MaterialContext, policy, rop: int, monthly_estimate: Decimal, trace: dict[str, str]
) -> tuple[int, tuple[str, ...]]:
    """Max per A5, and the review flags.

    ``Max = ROP + max( ceil(monthly estimate x order_cycle_months), ceil(mean issue size) )``, floored at the ROP. A Max above
    ``max_cover_flag_months`` of the material's OWN usage (its mean monthly quantity, not the estimate) is flagged, never capped.
    """
    sizing = policy.oar_sizing
    cycle_term = ceil_units(monthly_estimate * sizing.order_cycle_months)
    issue_term = ceil_units(context.mean_issue_size) if context.mean_issue_size is not None else 0
    if context.mean_issue_size is None:
        trace["issue_size"] = "NOT_AVAILABLE"
    unfloored = rop + max(cycle_term, issue_term)
    max_stock = max(unfloored, rop)
    trace.update(
        order_cycle_months=str(sizing.order_cycle_months),
        order_cycle_term=str(cycle_term),
        issue_size_term=str(issue_term),
        max_stock_floor="ROP",
        max_stock_floor_applied="true" if max_stock != unfloored else "false",
        rounding_method="CEILING",
    )
    trace.update(peak_month_entries(context))
    flags: list[str] = []
    usage = context.mean_monthly_qty
    if usage is not None and usage > 0 and Decimal(max_stock) > usage * sizing.max_cover_flag_months:
        flags.append(f"MAX_ABOVE_{sizing.max_cover_flag_months}M_USAGE")
    return max_stock, tuple(flags)
