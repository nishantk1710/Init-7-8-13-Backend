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

* **B2, few expected events** -- when the material is expected to have fewer than ``exact_tail_below_events`` demand events in
  its lead time, the normal approximation is not valid and rounding it up overshoots (0.17 expected issues of 1 unit at 98%:
  raw ROP 1.016, rounded to 2, when 1 unit already covers 98.7%). The ROP is then the exact compound-Poisson quantile
  (:mod:`.tail`), and at least 1 whenever there is any demand, as in every other path.

``Max = ROP + max( ceil(monthly mean x order_cycle_months), ceil(mean issue size) )``, floored at the ROP (see
:func:`.common.max_and_flags`).

LUMPY demand will use the Monte Carlo simulation (B3); until it is decided after the backtest it takes B2 and says so in the
trace (``lumpy_path``).

Nothing is invented: no service level, no lead time, no history means no value (``NOT_EVALUABLE``), and a material with
no usable history is either left alone or, if critical, sent to a reviewer (Section D).
"""

from __future__ import annotations

from decimal import Decimal

from app.initiatives.i7.features.oar_window import HistoryTier
from app.initiatives.i7.inventory import safety_stock
from app.initiatives.i7.inventory.types import CalculationStatus, SafetyStockResult
from app.initiatives.i7.oar.sizing import tail
from app.initiatives.i7.oar.sizing.base import MaterialContext, OarSizer, SizingResult, SizingStatus
from app.initiatives.i7.oar.sizing.common import Blocked, ceil_units, history_outcome, max_and_flags, resolve_inputs
from app.initiatives.i7.oar.sizing.registry import register

PATH_NORMAL = "NORMAL_APPROXIMATION"
PATH_COMPOUND_POISSON = "COMPOUND_POISSON"
PATH_EXACT_TAIL = "COMPOUND_POISSON_EXACT_TAIL"

_FREQUENT = frozenset({"SMOOTH", "ERRATIC"})


@register("oar_statistic")
class StatisticSizer(OarSizer):
    def size(self, context: MaterialContext, policy) -> SizingResult:
        sizing = policy.oar_sizing
        trace: dict[str, str] = {}

        def make(status: SizingStatus, **fields) -> SizingResult:
            return SizingResult(
                status=status,
                method_requested=sizing.method,
                method_used=self.method,
                history_tier=context.history_tier,
                demand_pattern=context.demand_pattern,
                lead_time_source=context.lead_time_source,
                age_source=context.age_source,
                issue_size_source=context.issue_size_source,
                **fields,
            )

        def not_evaluable(reason: str, detail: str) -> SizingResult:
            return make(SizingStatus.NOT_EVALUABLE, blocking_reason=reason, detail=detail, trace=trace)

        outcome = history_outcome(context, policy, make, trace)
        if outcome is not None:
            return outcome

        inputs = resolve_inputs(context, policy, trace)
        if isinstance(inputs, Blocked):
            return not_evaluable(inputs.reason, inputs.detail)

        months, monthly = context.window_months, context.mean_monthly_qty
        if monthly is None or context.demand_months is None or not months:
            return not_evaluable(
                CalculationStatus.NOT_EVALUABLE_INSUFFICIENT_DEMAND.value, "the usage statistics are not available"
            )

        tier = context.history_tier
        normal = (
            tier == HistoryTier.RICH.value
            and context.demand_pattern in _FREQUENT
            and context.std_monthly_qty is not None
        )
        z, lm, sigma_lm = inputs.z, inputs.lead_time_months, inputs.sigma_lead_time_months
        if normal:
            trace["path"] = PATH_NORMAL
            cover_result: SafetyStockResult = safety_stock.normal(z, lm, context.std_monthly_qty, monthly, sigma_lm)
            expected_ltd = monthly * lm
            trace.update(d_avg=str(monthly), sigma_d=str(context.std_monthly_qty))
            exact = None
        else:
            trace["path"] = PATH_COMPOUND_POISSON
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
            events_in_lead_time = lm / interval
            trace.update(
                p_interval_months=str(interval),
                lambda_lead_time=str(events_in_lead_time),
                mu_nz=str(context.mean_nonzero_qty),
                sigma_nz=str(sigma_nz),
            )
            exact = None
            if events_in_lead_time < Decimal(str(sizing.exact_tail_below_events)) and cover_result.status is CalculationStatus.SUCCESS:
                exact = tail.exact_quantile(
                    float(inputs.service_level), float(events_in_lead_time), float(context.mean_nonzero_qty), float(sigma_nz)
                )
        if cover_result.status is not CalculationStatus.SUCCESS:
            return not_evaluable(cover_result.status.value, cover_result.detail or "the variability cover failed")

        approx_raw = expected_ltd + cover_result.raw_safety_stock
        if exact is None:
            cover = cover_result.raw_safety_stock
            rop = ceil_units(approx_raw)
            trace["rop_raw"] = str(approx_raw)
        else:
            # The normal approximation is kept in the trace beside the exact answer, so the two can be told apart.
            trace.update(
                path=PATH_EXACT_TAIL,
                normal_approximation_cover=str(cover_result.raw_safety_stock),
                normal_approximation_rop_raw=str(approx_raw),
                normal_approximation_rop=str(ceil_units(approx_raw)),
                events_k=str(exact.events),
                events_k_probability=str(round(exact.events_probability, 6)),
                tail_quantile=str(exact.quantile),
                tail_probability=str(round(exact.probability, 6)),
            )
            rop = max(exact.quantile, 1)
            trace["rop_raw"] = str(exact.quantile)
            trace["rop_floor_applied"] = "true" if rop != exact.quantile else "false"
            cover = Decimal(rop) - expected_ltd
        trace.update(expected_lead_time_demand=str(expected_ltd), variability_cover=str(cover))

        max_stock, flags, action = max_and_flags(context, policy, rop, monthly, trace)
        return make(
            SizingStatus.SIZED,
            rop=rop,
            max_stock=max_stock,
            safety_stock=0,
            action=action,
            review_flags=flags,
            trace=trace,
        )
