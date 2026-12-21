"""``oar_model``: SES or SBA on the material's own monthly usage (LightGBM is Phase 4).

Sections C0, C1, C2a, C2b and C4 of ``docs/i07_oar_sizing_methods.md``.

**A forecast becomes a ROP (C0).** The model gives a monthly rate ``F``. One-step-ahead in-sample forecasts over the effective
window give the errors ``e_t = actual_t - forecast_t``; ``sigma_e`` is their RMSE, zero months included, and needs at least
``min_error_points`` of them::

    variability_cover = z x sqrt( Lm x sigma_e^2 + F^2 x sigma_Lm^2 )      (z x sigma_e x sqrt(Lm) plus the lead-time spread)
    ROP = ceil( F x Lm + variability_cover )

The cover is INSIDE the ROP and kept in the trace. **Safety stock is not recommended: it is 0.** Max is the shared A5 rule with ``F``
as the monthly estimate.

**Which model (C1, ``auto``).**

=====================================  ==========================================================
RICH, SMOOTH / ERRATIC, 12+ months      SES   (``ses_min_effective_months``)
RICH, INTERMITTENT / LUMPY              SBA
SPARSE, 2+ demand months                SBA   (``sba_min_demand_months``)
SPARSE, fewer                           ``oar_statistic`` (reason recorded)
=====================================  ==========================================================

SBA is used only when at least ``exact_tail_below_events`` demand events are expected in the lead time; below that its
normal-error cover is not valid and ``oar_statistic`` (exact tail) answers, with ``FEW_EXPECTED_EVENTS_IN_LEAD_TIME`` recorded.

``I7_OAR_MODEL_TYPE=ses`` or ``sba`` forces that model where its data rule is met. **LightGBM** (``model_type`` ``lightgbm``, or ``auto`` with
``I7_OAR_LIGHTGBM_ENABLED``) answers first, but only from an APPROVED artifact (its saved gate passed and the switch is on; the caller loads it
into ``MaterialContext.lightgbm``), only for a demand pattern whose gate passed, with at least ``lightgbm_min_effective_months`` of history and
a quantile model for the material's service level. The quantile model's output IS the lead-time demand covered at the service level, so it is
the ROP (at least 1: there is demand); ``variability_cover = ROP - E[LTD]`` is trace only. The same few-events rule as SBA applies. When any of
that is not met the chain records why (``LIGHTGBM_NOT_AVAILABLE``, ``LIGHTGBM_NEEDS_12_MONTHS``, ``LIGHTGBM_NOT_VALIDATED_FOR_<pattern>``,
``LIGHTGBM_NO_MODEL_FOR_SERVICE_LEVEL``) and carries on with the model ``auto`` would pick -- it never raises.

**The chain.** SES or SBA, then ``oar_statistic``, then Section D. Every step down is recorded, in order, in ``fallback_reason``.
Section D and the blockers (service level, lead time) are decided first, so a missing input is never mistaken for a fallback.

**Guards (C4).** A negative or non-finite forecast is treated as 0 and recorded. A forecast of 0 cannot size a ROP, so it falls to
``oar_statistic``. A model ROP more than ``model_diverge_ratio`` times, or less than that fraction of, the statistic ROP is flagged
``MODEL_DIVERGES_FROM_STATISTIC`` -- flagged, never overridden.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from app.initiatives.i7.features.oar_window import HistoryTier
from app.initiatives.i7.forecasting import lightgbm_model as lgbm
from app.initiatives.i7.forecasting import sba, ses
from app.initiatives.i7.inventory import safety_stock
from app.initiatives.i7.inventory.types import CalculationStatus
from app.initiatives.i7.oar.sizing.base import MaterialContext, OarSizer, SizingResult, SizingStatus
from app.initiatives.i7.oar.sizing.common import Blocked, ceil_units, history_outcome, max_and_flags, resolve_inputs
from app.initiatives.i7.oar.sizing.registry import register
from app.initiatives.i7.oar.sizing.statistic import StatisticSizer

LIGHTGBM_NOT_AVAILABLE = "LIGHTGBM_NOT_AVAILABLE"
DIVERGES = "MODEL_DIVERGES_FROM_STATISTIC"
MODEL_SES, MODEL_SBA, MODEL_LIGHTGBM = "ses", "sba", "lightgbm"

_FREQUENT = frozenset({"SMOOTH", "ERRATIC"})
_SLOW = frozenset({"INTERMITTENT", "LUMPY"})
RECENT_MONTHS = 12
"""The look-back of the "forecast is 0 but the material had demand" guard (C4)."""


@dataclass(frozen=True)
class Fit:
    """A model fitted to one series: its forecast, its in-sample errors and the trace of how."""

    model: str
    forecast: Decimal
    errors: tuple[Decimal, ...]
    trace: dict[str, str]


def _choose(context: MaterialContext, policy) -> tuple[str | None, str | None]:
    """``(model, None)``, or ``(None, why no model applies)``."""
    sizing = policy.oar_sizing
    tier = context.history_tier
    forced = sizing.model_type if sizing.model_type in (MODEL_SES, MODEL_SBA) else None
    if forced is None:
        if tier == HistoryTier.RICH.value:
            if context.demand_pattern in _FREQUENT:
                model = MODEL_SES
            elif context.demand_pattern in _SLOW:
                model = MODEL_SBA
            else:
                return None, "PATTERN_UNCLASSIFIED"
        elif tier == HistoryTier.SPARSE.value:
            if (context.demand_months or 0) < sizing.sba_min_demand_months:
                return None, f"SPARSE_UNDER_{sizing.sba_min_demand_months}_DEMAND_MONTHS"
            model = MODEL_SBA
        else:  # Section D tiers never get here
            return None, "NO_USABLE_HISTORY"
    else:
        model = forced

    if model == MODEL_SES and (context.window_months or 0) < sizing.ses_min_effective_months:
        return None, f"SES_NEEDS_{sizing.ses_min_effective_months}_MONTHS"
    if model == MODEL_SBA and (context.demand_months or 0) < sizing.sba_min_demand_months:
        return None, f"SBA_NEEDS_{sizing.sba_min_demand_months}_DEMAND_MONTHS"
    return model, None


def _fit(model: str, values: list[Decimal], policy) -> Fit | str:
    """The fitted model, or the reason it cannot be fitted."""
    sizing = policy.oar_sizing
    if model == MODEL_SES:
        if len(values) < ses.MINIMUM_OBSERVATIONS:
            return "SERIES_TOO_SHORT"
        alpha = ses.select_alpha(values, tuple(sizing.ses_alpha_grid))
        fitted = ses.one_step_forecasts(values, alpha)
        forecast = ses.fit_level(values, alpha)
        info = {"model": MODEL_SES, "alpha": str(alpha), "final_level": str(forecast), "alpha_criterion": "one_step_absolute_error"}
    else:
        alpha = sba.select_alpha(values, tuple(sizing.sba_alpha_grid))
        state = sba.smooth(values, alpha)
        if state is None:
            return "SBA_NEEDS_2_DEMAND_EVENTS"
        fitted = sba.one_step_forecasts(values, alpha)
        forecast = sba.rate_of(state, alpha)
        info = {
            "model": MODEL_SBA, "alpha": str(alpha), "z_final": str(state[0]), "p_final": str(state[1]),
            "demand_events": str(state[2]), "alpha_criterion": "final_rate_against_mean_demand",
        }
    errors = tuple(actual - predicted for actual, predicted in zip(values, fitted) if predicted is not None)
    return Fit(model, forecast, errors, info)


fit_model = _fit
"""SES or SBA fitted to a series (its forecast and in-sample errors): public for the LightGBM gate, which compares against them."""


@register("oar_model")
class ModelSizer(OarSizer):
    def size(self, context: MaterialContext, policy) -> SizingResult:
        sizing = policy.oar_sizing
        trace: dict[str, str] = {}
        steps: list[str] = []

        def make(status: SizingStatus, **fields) -> SizingResult:
            fields.setdefault("fallback_reason", ";".join(steps) or None)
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

        def fall_back(reason: str) -> SizingResult:
            """Down one step: ``oar_statistic``, with the whole chain so far recorded."""
            steps.append(reason)
            stat = StatisticSizer().size(context, policy)
            return replace(
                stat,
                method_requested=sizing.method,
                fallback_reason=";".join(steps),
                trace={**stat.trace, "fallback_from": "oar_model", "fallback_chain": ";".join(steps), **{f"model_{k}": v for k, v in trace.items()}},
            )

        def conclude(rop: int, max_stock: int, flags, action, model_type: str, model_version: str | None = None) -> SizingResult:
            """C4, against the statistic: a model ROP far from the statistic's is FLAGGED, never overridden."""
            flags = list(flags)
            statistic = StatisticSizer().size(context, policy)
            if statistic.is_sized:
                trace["statistic_rop"] = str(statistic.rop)
                ratio = Decimal(str(sizing.model_diverge_ratio))
                if Decimal(rop) > ratio * statistic.rop or Decimal(rop) * ratio < statistic.rop:
                    flags.append(DIVERGES)
            else:
                trace["statistic_rop"] = f"NOT_AVAILABLE ({statistic.blocking_reason})"
            return make(
                SizingStatus.SIZED,
                rop=rop,
                max_stock=max_stock,
                safety_stock=0,
                model_type=model_type,
                model_version=model_version,
                action=action,
                review_flags=tuple(flags),
                trace=trace,
            )

        outcome = history_outcome(context, policy, make, trace)
        if outcome is not None:
            return outcome

        inputs = resolve_inputs(context, policy, trace)
        if isinstance(inputs, Blocked):
            return make(SizingStatus.NOT_EVALUABLE, blocking_reason=inputs.reason, detail=inputs.detail, trace=trace)

        if sizing.model_type == MODEL_LIGHTGBM or (sizing.model_type == "auto" and sizing.lightgbm_enabled):
            answered = self._lightgbm(context, policy, inputs, trace, steps, fall_back, conclude)
            if answered is not None:
                return answered

        model, why = _choose(context, policy)
        if model is None:
            return fall_back(why)

        if model == MODEL_SBA and context.demand_months:
            # SBA's cover is a normal approximation on its forecast error, which is not valid when fewer than
            # ``exact_tail_below_events`` demand events are expected in the lead time (the same reason ``oar_statistic`` uses
            # the exact tail there). The statistic answers instead, and the step is recorded.
            events = inputs.lead_time_months * Decimal(context.demand_months) / Decimal(context.window_months or 1)
            trace["expected_events_in_lead_time"] = str(events)
            if events < Decimal(str(sizing.exact_tail_below_events)):
                return fall_back("FEW_EXPECTED_EVENTS_IN_LEAD_TIME")

        series = context.monthly_qty
        if series is None:
            return fall_back("NO_MONTHLY_SERIES")
        if context.window_months is not None and len(series) != context.window_months:
            return fall_back("SERIES_LENGTH_MISMATCH")
        values = [max(Decimal(v), Decimal(0)) for v in series]

        fit = _fit(model, values, policy)
        if isinstance(fit, str):
            return fall_back(fit)
        trace.update(fit.trace)
        if len(fit.errors) < sizing.min_error_points:
            trace["error_points"] = str(len(fit.errors))
            return fall_back(f"TOO_FEW_ERROR_POINTS_{len(fit.errors)}_OF_{sizing.min_error_points}")

        # --- C4: the forecast ------------------------------------------------------------------------------------
        forecast = fit.forecast
        if not forecast.is_finite() or forecast < 0:
            trace["forecast_clamped_to_zero"] = str(forecast)
            forecast = Decimal(0)
        trace["forecast_monthly"] = str(forecast)
        if forecast == 0:
            recent = any(v > 0 for v in values[-RECENT_MONTHS:])
            return fall_back("FORECAST_ZERO_WITH_RECENT_DEMAND" if recent else "FORECAST_ZERO")

        # --- C0 --------------------------------------------------------------------------------------------------
        n = Decimal(len(fit.errors))
        sigma_e = (sum((e * e for e in fit.errors), Decimal(0)) / n).sqrt()
        z, lm, sigma_lm = inputs.z, inputs.lead_time_months, inputs.sigma_lead_time_months
        cover_result = safety_stock.normal(z, lm, sigma_e, forecast, sigma_lm)
        if cover_result.status is not CalculationStatus.SUCCESS:
            return fall_back(cover_result.status.value)
        cover = cover_result.raw_safety_stock
        expected_ltd = forecast * lm
        rop = ceil_units(expected_ltd + cover)
        trace.update(
            error_points=str(len(fit.errors)),
            sigma_e=str(sigma_e),
            demand_error_cover=str(z * sigma_e * lm.sqrt()),
            expected_lead_time_demand=str(expected_ltd),
            variability_cover=str(cover),
            rop_raw=str(expected_ltd + cover),
            path="MODEL_FORECAST",
        )
        max_stock, flags, action = max_and_flags(context, policy, rop, forecast, trace)

        return conclude(rop, max_stock, flags, action, fit.model)

    def _lightgbm(self, context: MaterialContext, policy, inputs, trace, steps, fall_back, conclude) -> SizingResult | None:
        """LightGBM's answer, or ``None`` after recording in ``steps`` why it cannot answer (the chain then carries on)."""
        sizing = policy.oar_sizing
        artifact = context.lightgbm
        if artifact is None:
            steps.append(LIGHTGBM_NOT_AVAILABLE)
            return None
        if (context.window_months or 0) < sizing.lightgbm_min_effective_months:
            steps.append(f"LIGHTGBM_NEEDS_{sizing.lightgbm_min_effective_months}_MONTHS")
            return None
        pattern = context.demand_pattern or "UNCLASSIFIED"
        if pattern not in artifact.segments_passed:
            steps.append(f"LIGHTGBM_NOT_VALIDATED_FOR_{pattern}")
            return None
        level = lgbm.level_key(inputs.service_level)
        if level not in artifact.models.quantile:
            steps.append("LIGHTGBM_NO_MODEL_FOR_SERVICE_LEVEL")
            return None
        series = context.monthly_qty
        if series is None or context.window_start is None or (context.window_months is not None and len(series) != context.window_months):
            return None  # the chain's own series check records it, once

        if context.demand_months:
            events = inputs.lead_time_months * Decimal(context.demand_months) / Decimal(context.window_months or 1)
            trace["expected_events_in_lead_time"] = str(events)
            if events < Decimal(str(sizing.exact_tail_below_events)):
                return fall_back("FEW_EXPECTED_EVENTS_IN_LEAD_TIME")

        values = [max(Decimal(v), Decimal(0)) for v in series]
        lm = inputs.lead_time_months
        next_month = (context.window_start.month - 1 + len(values)) % 12 + 1
        price = float(context.unit_price) if context.unit_price is not None else None
        try:
            features = lgbm.oar_features(values, next_month, float(lm), context.criticality, price)
            score = lgbm.score_oar(artifact.models, features, level)
        except Exception as exc:  # a scoring failure never fails the row
            trace["lightgbm_error"] = type(exc).__name__
            return fall_back("LIGHTGBM_SCORE_FAILED")

        forecast = Decimal(str(round(score.rate, 6)))
        trace["forecast_monthly"] = str(forecast)
        if forecast == 0:
            recent = any(v > 0 for v in values[-RECENT_MONTHS:])
            return fall_back("FORECAST_ZERO_WITH_RECENT_DEMAND" if recent else "FORECAST_ZERO")

        raw = Decimal(str(round(score.quantile, 6)))
        rop = max(ceil_units(raw), 1)
        expected_ltd = forecast * lm
        trace.update(
            path="LIGHTGBM_QUANTILE",
            model="lightgbm",
            lightgbm_service_level=level,
            lightgbm_feature_version=artifact.models.feature_version,
            lightgbm_model_version=artifact.version,
            horizon_months=str(lgbm.horizon_months(float(lm))),
            lightgbm_quantile_raw=str(raw),
            expected_lead_time_demand=str(expected_ltd),
            variability_cover=str(raw - expected_ltd),
            rop_raw=str(raw),
            rop_floor_applied="true" if rop != ceil_units(raw) else "false",
        )
        for rank, (name, value) in enumerate(score.contributions, start=1):
            trace[f"lightgbm_contrib_{rank}"] = f"{name}:{value:+.4f}"
        max_stock, flags, action = max_and_flags(context, policy, rop, forecast, trace)
        return conclude(rop, max_stock, flags, action, MODEL_LIGHTGBM, artifact.version)
