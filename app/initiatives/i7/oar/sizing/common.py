"""What the own-usage sizers (``oar_statistic``, ``oar_model``) share.

Section D (no or too little history), the inputs every value needs (service level, lead time), and Max with its flags
(A5). Written once so the two methods cannot disagree on any of it.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Callable

from app.initiatives.i7.contracts import Criticality
from app.initiatives.i7.features.oar_window import HistoryTier
from app.initiatives.i7.inventory import service_level
from app.initiatives.i7.inventory.types import CalculationStatus
from app.initiatives.i7.oar.sizing.base import (
    CRITICALITY_REVIEW,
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


def is_critical(context: MaterialContext, policy) -> bool:
    """CRITICAL / IMPACT / INSURANCE: the conversion policy's own qualifying tiers."""
    return (context.criticality or "").strip().upper() in set(policy.conversion_triggers.criticality_trigger_tiers or ())


def history_outcome(context: MaterialContext, policy, make: Maker, trace: dict[str, str]) -> SizingResult | None:
    """Section D: the result for a material with no usable history, or ``None`` when it has some to size from.

    * MISSING_DATA, or no tier at all: not evaluable (fails closed).
    * NONE or TOO_NEW, critical: no value, ``CRITICALITY_REVIEW`` with the insurance minimum on offer in the trace.
    * NONE or TOO_NEW, anything else: not evaluable, ``INSUFFICIENT_HISTORY``.
    """
    sizing = policy.oar_sizing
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
    if is_critical(context, policy):
        trace["insurance_min_rop"] = str(sizing.insurance_min_rop)
        trace["insurance_min_max"] = str(sizing.insurance_min_max)
        lead = (
            f"No usage in the last {months} months." if tier == HistoryTier.NONE.value
            else f"Only {months} month(s) of usage history."
        )
        return make(
            SizingStatus.CRITICALITY_REVIEW,
            action=CRITICALITY_REVIEW,
            detail=(
                f"{lead} Confirm whether this part is a production stopper. If not, change its criticality to "
                "Normal and it stays on OAR. If it is, approve an insurance minimum."
            ),
            trace=trace,
        )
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


def max_and_flags(
    context: MaterialContext, policy, rop: int, monthly_estimate: Decimal, trace: dict[str, str]
) -> tuple[int, tuple[str, ...], str | None]:
    """Max per A5, and the review flags.

    ``Max = ROP + max( ceil(monthly estimate x order_cycle_months), ceil(mean issue size) )``, floored at the ROP. A Max above
    ``max_cover_flag_months`` of the material's OWN usage (its mean monthly quantity, not the estimate) is flagged, never capped.
    A CRITICAL / IMPACT / INSURANCE material with SPARSE history is sized and flagged for a criticality review.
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
    flags: list[str] = []
    usage = context.mean_monthly_qty
    if usage is not None and usage > 0 and Decimal(max_stock) > usage * sizing.max_cover_flag_months:
        flags.append(f"MAX_ABOVE_{sizing.max_cover_flag_months}M_USAGE")
    action = None
    if context.history_tier == HistoryTier.SPARSE.value and is_critical(context, policy):
        flags.append(CRITICALITY_REVIEW)
        action = CRITICALITY_REVIEW
    return max_stock, tuple(flags), action
