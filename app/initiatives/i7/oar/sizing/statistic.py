"""``oar_statistic``: the material's own usage, no model.

Section B of ``docs/i07_oar_sizing_methods.md``. Everything is read from the :class:`MaterialContext` (the ``oar_*``
feature columns over the effective window) and the policy; the arithmetic is the existing one:

* **B1, SMOOTH and ERRATIC (RICH history)** -- ``inventory.safety_stock.normal``::

      variability_cover = z x sqrt( Lm x sigma^2 + D^2 x sigma_Lm^2 ),   E[LTD] = D x Lm

* **B2, everything slower (INTERMITTENT, LUMPY, SPARSE)** -- ``inventory.safety_stock.compound_poisson``, a demand event
  being a non-zero month::

      p = window months / demand months,  lambda = Lm / p
      variability_cover = z x sqrt( lambda x ( sigma_nz^2 + mu_nz^2 ) ),   E[LTD] = lambda x mu_nz

Both give ``ROP = ceil( E[LTD] + variability_cover )``. The cover is what used to be called safety stock; it is INSIDE the ROP and
kept in the trace as ``variability_cover``. **Safety stock itself is not recommended: it is 0.**

``Max = ROP + max( ceil(monthly mean x order_cycle_months), ceil(mean issue size) )``, floored at the ROP. A Max above
``max_cover_flag_months`` of the material's own usage is flagged for review, never capped.

LUMPY demand will use the Monte Carlo simulation (B3) once the monthly series travels with the context; until then it takes
B2 and says so in the trace (``lumpy_path``).

Nothing is invented: no service level, no lead time, no history means no value (``NOT_EVALUABLE``), and a material with
no usable history is either left alone or, if critical, sent to a reviewer (Section D).
"""

from __future__ import annotations

from decimal import ROUND_CEILING, Decimal

from app.initiatives.i7.contracts import Criticality
from app.initiatives.i7.features.oar_window import HistoryTier
from app.initiatives.i7.inventory import safety_stock, service_level
from app.initiatives.i7.inventory.types import CalculationStatus, SafetyStockResult
from app.initiatives.i7.oar.sizing.base import (
    CRITICALITY_REVIEW,
    SERVICE_LEVEL_UNSET,
    MaterialContext,
    OarSizer,
    SizingResult,
    SizingStatus,
)
from app.initiatives.i7.oar.sizing.registry import register
from app.initiatives.i7.recommendations.types import INCOMPLETE_HISTORY_WINDOW, INSUFFICIENT_HISTORY

PATH_NORMAL = "NORMAL_APPROXIMATION"
PATH_COMPOUND_POISSON = "COMPOUND_POISSON"

_FREQUENT = frozenset({"SMOOTH", "ERRATIC"})


def _ceil(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def _tier(raw: str | None) -> Criticality | None:
    """The stored tier as the policy's enum; ``None`` for absent or unrecognised text (never guessed into a tier)."""
    if raw is None:
        return None
    try:
        return Criticality(str(raw).strip().upper())
    except ValueError:
        return None


@register("oar_statistic")
class StatisticSizer(OarSizer):
    def size(self, context: MaterialContext, policy) -> SizingResult:
        sizing = policy.oar_sizing
        trace: dict[str, str] = {}
        tier = context.history_tier
        critical = (context.criticality or "").strip().upper() in set(policy.conversion_triggers.criticality_trigger_tiers or ())
        months = context.window_months

        def result(status: SizingStatus, **fields) -> SizingResult:
            return SizingResult(
                status=status,
                method_requested=sizing.method,
                method_used=self.method,
                history_tier=tier,
                demand_pattern=context.demand_pattern,
                lead_time_source=context.lead_time_source,
                age_source=context.age_source,
                issue_size_source=context.issue_size_source,
                **fields,
            )

        def not_evaluable(reason: str, detail: str) -> SizingResult:
            return result(SizingStatus.NOT_EVALUABLE, blocking_reason=reason, detail=detail, trace=trace)

        # --- Section D: no or too little history ---------------------------------------------------------------
        if tier == HistoryTier.MISSING_DATA.value or tier is None:
            return not_evaluable(
                INCOMPLETE_HISTORY_WINDOW,
                "the usage window cannot be vouched for (a month is missing or incomplete), so nothing is sized",
            )
        if tier in (HistoryTier.NONE.value, HistoryTier.TOO_NEW.value):
            minimum = policy.history_gate.minimum_history_months
            if critical:
                trace["insurance_min_rop"] = str(sizing.insurance_min_rop)
                trace["insurance_min_max"] = str(sizing.insurance_min_max)
                lead = (
                    f"No usage in the last {months} months." if tier == HistoryTier.NONE.value
                    else f"Only {months} month(s) of usage history."
                )
                return result(
                    SizingStatus.CRITICALITY_REVIEW,
                    action=CRITICALITY_REVIEW,
                    detail=(
                        f"{lead} Confirm whether this part is a production stopper. If not, change its criticality to "
                        "Normal and it stays on OAR. If it is, approve an insurance minimum."
                    ),
                    trace=trace,
                )
            why = (
                f"no usage in the last {months} months" if tier == HistoryTier.NONE.value
                else f"insufficient history – re-evaluated automatically once the window reaches {minimum} months"
            )
            return not_evaluable(INSUFFICIENT_HISTORY, why)

        # --- Inputs every value needs -------------------------------------------------------------------------
        level = service_level.resolve(policy.service_level, _tier(context.criticality), None)
        if level.status is not CalculationStatus.SUCCESS:
            reason = (
                SERVICE_LEVEL_UNSET
                if level.status is CalculationStatus.NOT_EVALUABLE_SERVICE_LEVEL_UNSET
                else level.status.value
            )
            return not_evaluable(reason, level.detail or "no service level could be resolved")
        z = level.z_factor
        trace["service_level"] = str(level.service_level)
        trace["z_factor"] = str(z)

        if context.lead_time_days is None or context.lead_time_days <= 0:
            return not_evaluable(
                CalculationStatus.NOT_EVALUABLE_LEAD_TIME.value,
                "no lead time from MARC PLIFZ, the median PO lead time or the policy default",
            )
        days_per_month = Decimal(str(policy.lead_time.days_per_month))
        lm = context.lead_time_days / days_per_month
        sigma_days = context.sigma_lead_time_days
        if sigma_days is None:
            sigma_days = context.lead_time_days * Decimal(str(policy.lead_time.planned_delivery_variability_factor))
            trace["sigma_lead_time_source"] = "POLICY_FACTOR"
        sigma_lm = sigma_days / days_per_month
        trace["lead_time_days"] = str(context.lead_time_days)
        trace["lead_time_months"] = str(lm)
        trace["sigma_lead_time_months"] = str(sigma_lm)

        monthly = context.mean_monthly_qty
        if monthly is None or context.demand_months is None or not months:
            return not_evaluable(
                CalculationStatus.NOT_EVALUABLE_INSUFFICIENT_DEMAND.value, "the usage statistics are not available"
            )

        # --- B1 or B2 -----------------------------------------------------------------------------------------
        normal = (
            tier == HistoryTier.RICH.value
            and context.demand_pattern in _FREQUENT
            and context.std_monthly_qty is not None
        )
        if normal:
            path = PATH_NORMAL
            cover_result: SafetyStockResult = safety_stock.normal(z, lm, context.std_monthly_qty, monthly, sigma_lm)
            expected_ltd = monthly * lm
            trace.update(d_avg=str(monthly), sigma_d=str(context.std_monthly_qty))
        else:
            path = PATH_COMPOUND_POISSON
            if context.demand_pattern == "LUMPY":
                trace["lumpy_path"] = "COMPOUND_POISSON (Monte Carlo is not wired yet)"
            if context.demand_months < 1 or context.mean_nonzero_qty is None:
                return not_evaluable(
                    CalculationStatus.NOT_EVALUABLE_INSUFFICIENT_DEMAND.value, "no month with demand in the window"
                )
            sigma_nz = context.std_nonzero_qty
            if sigma_nz is None:
                # One demand month has no spread to measure. Treated as steady demand, and said so.
                sigma_nz = Decimal(0)
                trace["sigma_nz_source"] = "ASSUMED_ZERO_SINGLE_DEMAND_MONTH"
            interval = Decimal(months) / Decimal(context.demand_months)
            cover_result = safety_stock.compound_poisson(z, lm, interval, context.mean_nonzero_qty, sigma_nz)
            expected_ltd = (lm / interval) * context.mean_nonzero_qty
            trace.update(
                p_interval_months=str(interval), mu_nz=str(context.mean_nonzero_qty), sigma_nz=str(sigma_nz)
            )
        trace["path"] = path
        if cover_result.status is not CalculationStatus.SUCCESS:
            return not_evaluable(cover_result.status.value, cover_result.detail or "the variability cover failed")

        cover = cover_result.raw_safety_stock
        rop = _ceil(expected_ltd + cover)
        trace.update(expected_lead_time_demand=str(expected_ltd), variability_cover=str(cover), rop_raw=str(expected_ltd + cover))

        # --- Max ----------------------------------------------------------------------------------------------
        cycle_term = _ceil(monthly * sizing.order_cycle_months)
        issue_term = _ceil(context.mean_issue_size) if context.mean_issue_size is not None else 0
        if context.mean_issue_size is None:
            trace["issue_size"] = "NOT_AVAILABLE"
        max_stock = rop + max(cycle_term, issue_term)
        floored = max(max_stock, rop)
        trace.update(
            order_cycle_months=str(sizing.order_cycle_months),
            order_cycle_term=str(cycle_term),
            issue_size_term=str(issue_term),
            max_stock_floor="ROP",
            max_stock_floor_applied="true" if floored != max_stock else "false",
            rounding_method="CEILING",
        )
        max_stock = floored

        flags: list[str] = []
        if monthly > 0 and Decimal(max_stock) > monthly * sizing.max_cover_flag_months:
            flags.append(f"MAX_ABOVE_{sizing.max_cover_flag_months}M_USAGE")
        action = None
        if tier == HistoryTier.SPARSE.value and critical:
            flags.append(CRITICALITY_REVIEW)
            action = CRITICALITY_REVIEW

        return result(
            SizingStatus.SIZED,
            rop=rop,
            max_stock=max_stock,
            safety_stock=0,
            action=action,
            review_flags=tuple(flags),
            trace=trace,
        )
