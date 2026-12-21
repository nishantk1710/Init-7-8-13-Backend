"""``similarity``: the donor-material estimate, exactly as it is today.

A wrapper, not a rewrite. The estimate, its confidence grade and its best similarity come from
:func:`app.initiatives.i7.oar.service.summarise_neighbours` -- the one place a run and a recalculation both get them --
and the history gate is :func:`app.initiatives.i7.recommendations.builder.history_gate_reason`, the one the recommendation
builder applies before it reads a similarity result. Nothing is recomputed here and no number is changed.

Two things stay with the recommendation builder, because they are about the run and not about this material: the
run-level blocking reasons (``NO_SIMILAR_MATERIALS_FOUND`` and the similarity run's own status strings) and the optional
credibility blend (``I7_OAR_BLEND_ENABLED``, deprecated). The ``blocking_reason`` returned here for a failed estimate is the
estimate's own status.
"""

from __future__ import annotations

from app.initiatives.i7.oar.sizing.base import (
    SERVICE_LEVEL_UNSET,
    MaterialContext,
    OarSizer,
    SizingResult,
    SizingStatus,
)
from app.initiatives.i7.oar.sizing.registry import register
from app.initiatives.i7.oar.types import EstimateStatus


@register("similarity")
class SimilaritySizer(OarSizer):
    def size(self, context: MaterialContext, policy) -> SizingResult:
        # Imported here: the builder and the engine import a great deal, and neither may import this package back.
        from app.initiatives.i7.oar.service import summarise_neighbours
        from app.initiatives.i7.recommendations.builder import history_gate_reason

        requested = policy.oar_sizing.method
        common = dict(
            method_requested=requested,
            method_used=self.method,
            history_tier=context.history_tier,
            demand_pattern=context.demand_pattern,
            lead_time_source=context.lead_time_source,
        )

        blocked = history_gate_reason(context.history_status, policy, context.conversion)
        if blocked is not None:
            return SizingResult(
                status=SizingStatus.NOT_EVALUABLE,
                blocking_reason=blocked,
                detail="the history gate stops this material before any similar material is read",
                trace={"history_status": str(context.history_status), "history_gate": blocked},
                **common,
            )

        grade, estimate, best = summarise_neighbours(context.neighbours, policy)
        trace = dict(estimate.trace)
        trace["estimate_status"] = estimate.status.value
        trace["neighbour_count"] = str(len(context.neighbours))
        if best is not None:
            trace["best_similarity"] = str(best)

        if estimate.status is not EstimateStatus.SUCCESS:
            reason = (
                SERVICE_LEVEL_UNSET
                if estimate.status is EstimateStatus.NOT_EVALUABLE_SERVICE_LEVEL_UNSET
                else estimate.status.value
            )
            return SizingResult(
                status=SizingStatus.NOT_EVALUABLE,
                blocking_reason=reason,
                detail=estimate.detail,
                confidence=grade.value,
                trace=trace,
                **common,
            )

        return SizingResult(
            status=SizingStatus.SIZED,
            rop=estimate.rop,
            max_stock=estimate.max_stock,
            safety_stock=estimate.safety_stock,
            confidence=grade.value,
            trace=trace,
            **common,
        )
