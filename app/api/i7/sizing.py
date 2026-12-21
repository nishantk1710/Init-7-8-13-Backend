"""The OAR sizing methods over HTTP: a reviewer's criticality choice, the pending criticality changes, the active method.

Registered before ``recommendations.router`` so ``/recommendations/criticality-downgrades`` is never read as a recommendation id.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.i7.actor import Actor, get_i7_actor
from app.api.i7.deps import get_session, load_latest_recommendation
from app.api.i7.recommendations import XLSX_MEDIA_TYPE, _display_fields_for
from app.api.i7.runs import last_rebuilt_at
from app.core.security import APPROVAL_STAGE_ROLES, CurrentUser, Roles, require_roles
from app.initiatives.i7.notifications import APPROVAL_ROLE_TO_ENTRA
from app.initiatives.i7.policy.dev_fixtures import oar_sizing_policy
from app.initiatives.i7.recommendations import ledger
from app.initiatives.i7.recommendations.sizing_view import parse_trace
from app.initiatives.i7.recommendations.types import WorkflowError
from app.initiatives.i7.reporting import criticality_downgrades as export_layout
from app.models.i7_recommendation import CriticalityReviewDecision, Recommendation, not_superseded
from app.schemas.i7.errors import conflict, forbidden
from app.schemas.i7.sizing import (
    CriticalityDowngrade,
    CriticalityDowngradeList,
    CriticalityReviewRequest,
    CriticalityReviewResponse,
    SizingMethodResponse,
)

router = APIRouter(tags=["i7-sizing"])


@router.post(
    "/recommendations/{recommendation_id}/criticality-review",
    response_model=CriticalityReviewResponse,
    summary="Answer a criticality review: Normal (not a production stopper) or the insurance minimum",
    description="A critical material with no usable usage history is given no ROP or Max: a reviewer decides. "
    "``NORMAL``: it is not a production stopper, so its criticality is to be changed to Normal (in SAP, by the usual process; "
    "nothing is written there) and it stays on OAR. The recommendation ends in DOWNGRADE_RECOMMENDED, which is not a "
    "rejection. ``INSURANCE_MINIMUM``: it is a production stopper; the insurance minimum offered with the review becomes the "
    "recommended ROP and Max (marked as not sized) and the row can be submitted. A comment is required. The decision is kept, so "
    "later runs do not ask again while the material's criticality and history tier are unchanged. The caller must hold the "
    "approval role they claim, and it must be one of the roles allowed to decide (``I7_OAR_CRITICALITY_REVIEW_ROLES``). Calls no SAP API.",
    responses={
        403: {"description": "The caller does not hold the claimed role, or that role may not answer a criticality review"},
        404: {"description": "Recommendation not found"},
        409: {"description": "The recommendation is not waiting for a criticality review"},
    },
)
def submit_criticality_review(
    recommendation_id: str,
    body: CriticalityReviewRequest,
    session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(get_i7_actor)],
    user: Annotated[CurrentUser, Depends(require_roles(*sorted(APPROVAL_STAGE_ROLES)))],
) -> CriticalityReviewResponse:
    claimed = APPROVAL_ROLE_TO_ENTRA.get(body.actor_role)
    if claimed is None or not user.has_any(claimed):
        raise forbidden("ROLE_NOT_HELD", f"You do not hold the {body.actor_role} approval role.", actor_role=str(body.actor_role))
    allowed = oar_sizing_policy().criticality_review_roles
    if body.actor_role.value not in allowed:
        raise forbidden(
            "ROLE_NOT_ALLOWED",
            f"{body.actor_role.value} may not answer a criticality review.",
            actor_role=body.actor_role.value,
            allowed_roles=list(allowed),
        )
    row = load_latest_recommendation(session, recommendation_id)
    try:
        ledger.choose_criticality_review(session, row, actor.id, body.choice, body.comment)
    except WorkflowError as exc:
        raise conflict("INVALID_CRITICALITY_REVIEW", str(exc)) from exc
    session.commit()
    return CriticalityReviewResponse(
        recommendation_id=row.recommendation_id,
        status=row.status,
        choice=body.choice,
        decided_by=actor.id,
        decided_at=row.criticality_review_at,
    )


@router.get(
    "/sizing-method",
    response_model=SizingMethodResponse,
    summary="The OAR sizing settings in force (Admin)",
    description="Read-only: the method that sizes OAR recommendations and its switches, from the deployment's settings.",
    dependencies=[Depends(require_roles(Roles.ADMIN))],
)
def get_sizing_method() -> SizingMethodResponse:
    policy = oar_sizing_policy()
    return SizingMethodResponse(
        method=policy.method,
        model_type=policy.model_type,
        shadow=policy.shadow,
        lightgbm_enabled=policy.lightgbm_enabled,
        donor_fallback_enabled=policy.donor_fallback_enabled,
        order_cycle_months=policy.order_cycle_months,
        insurance_min_rop=policy.insurance_min_rop,
        insurance_min_max=policy.insurance_min_max,
    )


def _pending_downgrades(session: Session, plant: str | None):
    """``(decision, newest row)`` for every active NORMAL decision, material order."""
    newest_ids = (
        select(func.max(Recommendation.id))
        .where(not_superseded())
        .group_by(Recommendation.sap_material_number, Recommendation.sap_plant_code)
    )
    statement = (
        select(CriticalityReviewDecision, Recommendation)
        .join(
            Recommendation,
            (Recommendation.sap_material_number == CriticalityReviewDecision.sap_material_number)
            & (Recommendation.sap_plant_code == CriticalityReviewDecision.sap_plant_code)
            & Recommendation.id.in_(newest_ids),
        )
        .where(CriticalityReviewDecision.superseded_at.is_(None), CriticalityReviewDecision.choice == "NORMAL")
        .order_by(CriticalityReviewDecision.sap_material_number, CriticalityReviewDecision.sap_plant_code)
    )
    if plant:
        statement = statement.where(CriticalityReviewDecision.sap_plant_code == plant)
    return session.execute(statement).all()


def _downgrade_item(decision: CriticalityReviewDecision, row: Recommendation, description: str | None) -> CriticalityDowngrade:
    trace = parse_trace(row.calculation_trace)

    def whole(key: str) -> int | None:
        try:
            return int(trace[key])
        except (KeyError, ValueError):
            return None

    return CriticalityDowngrade(
        recommendation_id=decision.recommendation_id,
        material=decision.sap_material_number,
        plant=decision.sap_plant_code,
        description=description,
        current_criticality=row.criticality,
        decided_by=decision.decided_by,
        decided_at=decision.decided_at,
        comment=decision.comment,
        history_tier=decision.history_tier,
        window_months=whole("usage_window_months"),
        issue_events=whole("usage_issue_events"),
    )


@router.get(
    "/recommendations/criticality-downgrades",
    response_model=CriticalityDowngradeList,
    summary="Criticality changes recommended and not yet made (the inventory team's list)",
    description="Materials a reviewer decided are not production stoppers, so their criticality is to be changed to Normal in SAP. "
    "``as_of`` is when the last pipeline run rebuilt the results: the list is what that run saw, not live SAP. "
    "A row leaves the list when the material's criticality changes (the next pipeline run notices) or its history tier changes and "
    "the question is asked again. Registered before /{recommendation_id}.",
)
def list_criticality_downgrades(
    session: Annotated[Session, Depends(get_session)],
    plant: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
) -> CriticalityDowngradeList:
    pairs = _pending_downgrades(session, plant)
    window = pairs[(page - 1) * page_size : page * page_size]
    descriptions = _display_fields_for(session, {decision.sap_material_number for decision, _ in window})
    return CriticalityDowngradeList(
        as_of=last_rebuilt_at(session),
        items=[_downgrade_item(d, r, descriptions.get(d.sap_material_number, (None, None))[0]) for d, r in window],
        total=len(pairs),
        page=page,
        page_size=page_size,
    )


@router.get(
    "/recommendations/criticality-downgrades/export",
    summary="The pending criticality changes as an Excel workbook",
    description="Every pending criticality change (no paging), one row per material-plant, for the inventory team to action in SAP.",
    response_class=Response,
)
def export_criticality_downgrades(session: Annotated[Session, Depends(get_session)], plant: str | None = None) -> Response:
    pairs = _pending_downgrades(session, plant)
    descriptions = _display_fields_for(session, {decision.sap_material_number for decision, _ in pairs})

    def rows():
        for decision, row in pairs:
            item = _downgrade_item(decision, row, descriptions.get(decision.sap_material_number, (None, None))[0])
            yield {
                export_layout.MATERIAL: item.material,
                export_layout.DESCRIPTION: item.description,
                export_layout.PLANT: item.plant,
                export_layout.CURRENT: item.current_criticality,
                export_layout.RECOMMENDED: item.recommended_criticality.title(),
                export_layout.DECIDED_BY: item.decided_by,
                export_layout.DECIDED_AT: item.decided_at.strftime("%Y-%m-%d %H:%M") if isinstance(item.decided_at, datetime) else None,
                export_layout.COMMENT: item.comment,
                export_layout.HISTORY: item.history_tier,
                export_layout.WINDOW: item.window_months,
                export_layout.ISSUES: item.issue_events,
            }

    workbook = export_layout.build_workbook(rows(), as_of=last_rebuilt_at(session))
    return Response(
        content=workbook.getvalue(),
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="i7-criticality-changes-{date.today().isoformat()}.xlsx"'},
    )
