"""/api/assistant/requests -- several materials checked in one go.

Off unless ``ASSISTANT_REQUESTS_ENABLED`` is set: every route answers 404 until
then. The rules live in :mod:`app.assistant.requests`; this module only turns
them into HTTP.

* ``POST /assistant/requests/preview`` -- what each material would ask. Writes
  nothing.
* ``POST /assistant/requests`` -- record the whole request, or nothing.
  422 names the line at fault; 409 lists the suggestions that moved since the
  preview, with their fresh values.
* ``GET /assistant/requests`` / ``GET /assistant/requests/{id}`` -- read back.
* ``GET /assistant/requests/upload-template`` / ``POST /assistant/requests/upload``
  -- the Excel template, and an uploaded copy read back as a list of
  materials. 422 lists every problem in the file. Writes nothing.
"""

from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, Request, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session as DbSession

from app.api.assistant.request_schemas import (
    CreateRequestBody,
    JustificationBriefModel,
    PreviewLineModel,
    PreviewRequest,
    PreviewResponse,
    ReasonCategoryModel,
    RequestLineModel,
    RequestListResponse,
    LinkJobResponse,
    LinkJobStepModel,
    RequestResponse,
    RequestSummaryModel,
    SavingModel,
    SkippedModel,
    SuggestedModel,
    UnitPriceModel,
    UploadResponse,
)
from app.api.assistant import approval_view
from app.api.assistant.schemas import ApprovalStatus, LinkedReservationModel, SessionDeclarationModel
from app.api.deps import Actor, get_current_actor
from app.assistant import departments as department_names
from app.assistant import link_job
from app.assistant import request_upload
from app.assistant import requests as request_service
from app.assistant import rr_approval
from app.assistant import script
from app.assistant.models import AssistantRequest, AssistantSession
from app.assistant.savings import UnitPrice
from app.assistant.session import Origin
from app.core import security
from app.core.config import Settings, get_settings
from app.core.db import get_db
from app.core.security import USER_ROLES, require_roles
from app.initiatives.i13.session_link import line_number_note
from app.shared.material_names import material_names

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

#: How long a read waits for material names right after a restart.
NAME_WAIT_SECONDS = 10


def _enabled(settings: Annotated[Settings, Depends(get_settings)]) -> None:
    if not settings.assistant_requests_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


router = APIRouter(
    prefix="/assistant/requests",
    tags=["assistant - multi-material requests"],
    dependencies=[Depends(_enabled)],
)

DbDep = Annotated[DbSession, Depends(get_db)]
ActorDep = Annotated[Actor, Depends(get_current_actor)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def _names(materials: list[str]) -> dict[str, str]:
    from app.shared import material_names as names_module

    names_module.wait_for_first_load(NAME_WAIT_SECONDS)
    return material_names(materials)


@router.post("/preview", response_model=PreviewResponse, summary="What each material would ask")
def preview(body: PreviewRequest, db: DbDep, settings: SettingsDep) -> PreviewResponse:
    lines = request_service.preview(
        db, [(m.material_id, m.plant) for m in body.materials], settings=settings
    )
    names = _names([line.material_id for line in lines])
    return PreviewResponse(
        max_lines=request_service.max_lines(settings),
        # Labelled as the conversation labels them (script._reason_field).
        reason_categories=[
            ReasonCategoryModel(value=c, label=c.replace("_", " ").title())
            for c in settings.assistant_justification_reason_category_list
        ],
        # As the conversation's declaration form offers them (script).
        fault_categories=[choice.value for choice in script.fault_category_choices()],
        recommendations=[
            ReasonCategoryModel(value=choice.value, label=choice.label)
            for choice in script.recommendation_choices()
        ],
        lines=[
            PreviewLineModel(
                material_id=line.material_id,
                material_description=names.get(line.material_id),
                plant=line.plant,
                kind=line.kind,
                reason=line.reason,
                facts=line.facts,
                unit_exists=line.unit_exists,
                also_matched=line.also_matched,
                suggestion=(
                    SuggestedModel(
                        quantity=None if line.suggestion.quantity is None else str(line.suggestion.quantity),
                        reason=line.suggestion.reason,
                        window_start=line.suggestion.window_start,
                        window_end=line.suggestion.window_end,
                        window_months=line.suggestion.window_months,
                    )
                    if line.suggestion is not None
                    else None
                ),
                unit_price=(
                    UnitPriceModel(
                        price=None if line.price.price is None else str(line.price.price),
                        currency=line.price.currency,
                        missing=line.price.missing,
                        note=line.price.note,
                    )
                    if line.price is not None
                    else None
                ),
                pattern=line.pattern,
            )
            for line in lines
        ],
    )


@router.post(
    "",
    response_model=RequestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record a multi-material request -- every line, or nothing",
)
def create_request(
    body: CreateRequestBody,
    background: BackgroundTasks,
    request: Request,
    db: DbDep,
    actor: ActorDep,
    settings: SettingsDep,
) -> RequestResponse:
    lines = [
        request_service.LineAnswers(
            material_id=line.material_id,
            plant=line.plant,
            department=line.department,
            decision=line.decision,
            quantity=line.quantity,
            window_start=line.window_start,
            window_end=line.window_end,
            purpose=line.purpose,
            reason_category=line.reason_category,
            free_text=line.free_text,
            seen_suggested_quantity=line.seen_suggested_quantity,
            # Sent at all, as opposed to sent as null ("no suggestion was shown").
            check_seen="seen_suggested_quantity" in line.model_fields_set,
            declaration=line.declaration.as_answer() if line.declaration else None,
            required_quantity=line.required_quantity,
            quantity_choice=line.quantity_choice,
        )
        for line in body.lines
    ]
    try:
        created = request_service.create(
            db,
            plant=body.plant,
            lines=lines,
            idempotency_key=body.idempotency_key,
            requester=actor.id,
            # The declarer of any line's I08 declaration, as a name a person
            # reads: the signed-in user's, or the requester name sent (sign-in off).
            requester_name=security.current_user(request).name or None,
            requested_for=body.requested_for,
            origin=Origin(body.origin),
            department=body.department,
            department_note=body.department_note,
            settings=settings,
        )
    except request_service.RequestConflict as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(error), "changed": error.changed},
        ) from error
    except request_service.RequestError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": str(error), "line": error.line},
        ) from error

    # After the response: the per-material WATCH/ACT refresh the conversation
    # does inline. Twenty of them must not hold up the submit.
    background.add_task(request_service.apply_downstream, created.downstream_keys)
    return _request_response(db, created.request, replayed=created.replayed, settings=settings)


@router.get("", response_model=RequestListResponse, summary="Recent requests, newest first")
def list_requests(
    db: DbDep,
    settings: SettingsDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    approval_status: Annotated[
        ApprovalStatus | None,
        Query(
            alias="approvalStatus",
            description="Only requests with a line in this SAP approval status; not_raised: none raised in SAP yet. "
            "Ignored while approval tracking is off.",
        ),
    ] = None,
) -> RequestListResponse:
    where = None
    if approval_status and settings.assistant_rr_approval_enabled:
        where = rr_approval.request_filter(approval_status.upper())
    try:
        rows = request_service.recent(db, limit=limit, where=where)
    except DBAPIError:
        if where is None:
            raise
        # reservation_request_link not there yet (migration not run): the list, unfiltered.
        db.rollback()
        rows = request_service.recent(db, limit=limit)
    departments = request_service.departments_by_request(db, [r.id for r in rows])
    approvals = approval_view.request_statuses(db, [r.id for r in rows], settings=settings)
    return RequestListResponse(
        items=[
            RequestSummaryModel(
                request_id=r.id,
                plant=r.plant,
                requested_for=r.requested_for,
                issued_at=r.issued_at,
                line_count=r.line_count,
                skipped_count=len(json.loads(r.skipped or "[]")),
                department=_single(departments.get(r.id, [])),
                department_name=department_names.name_for(_single(departments.get(r.id, []))),
                departments=departments.get(r.id, []),
                approval_status=None if approvals is None else approvals.get(r.id, "not_raised"),
            )
            for r in rows
        ]
    )


# Declared before ``/{request_id}``, which would otherwise take the path.
@router.get(
    "/upload-template",
    response_class=Response,
    summary="The Excel template a request's materials are uploaded in",
    responses={200: {"content": {XLSX_MEDIA_TYPE: {}}}},
)
def upload_template(settings: SettingsDep) -> Response:
    return Response(
        content=request_upload.build_template(request_service.max_lines(settings)),
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{request_upload.TEMPLATE_FILE_NAME}"'},
    )


@router.post("/upload", response_model=UploadResponse, summary="The materials in an uploaded template")
def upload(
    settings: SettingsDep,
    file: UploadFile = File(..., description="The filled-in template, .xlsx"),
) -> UploadResponse:
    """Reads and checks the file; stores nothing. 422 ``{"errors": [...]}``
    lists every problem, so the file can be fixed in one go."""
    max_lines = request_service.max_lines(settings)
    # One byte past the limit is enough to know the file is too large.
    content = file.file.read(request_upload.MAX_UPLOAD_BYTES + 1)
    try:
        extracted = request_upload.extract(
            content, max_lines=max_lines, file_name=file.filename or ""
        )
    except request_upload.UploadError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": str(error), "errors": error.errors},
        ) from None
    return UploadResponse(
        plant=extracted.plant,
        materials=extracted.materials,
        row_count=extracted.row_count,
        duplicates=extracted.duplicates,
        max_lines=max_lines,
    )


@router.get("/{request_id}", response_model=RequestResponse, summary="One request, every line")
def get_request(request_id: str, db: DbDep, settings: SettingsDep) -> RequestResponse:
    try:
        request = request_service.load(db, request_id, settings)
    except request_service.RequestError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    return _request_response(db, request, settings=settings)


#: Any signed-in user with a role may press it: it changes no business record, only
#: refreshes what the page shows, and one job runs at a time whoever presses.
_ANY_USER = Depends(require_roles(*sorted(USER_ROLES)))


def _job_response(job, *, created: bool) -> LinkJobResponse:
    return LinkJobResponse(
        id=job.id,
        request_id=job.request_id,
        status=job.status,
        step=job.step,
        steps=[LinkJobStepModel(**step) for step in link_job.steps_of(job)],
        requested_at=job.requested_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        links=job.links,
        error=job.error,
        created=created,
    )


def _existing_request(db: DbSession, request_id: str, settings: Settings) -> None:
    try:
        request_service.load(db, request_id, settings)
    except request_service.RequestError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error


@router.post(
    "/{request_id}/link-reservation",
    response_model=LinkJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[_ANY_USER],
    summary="Pull the latest SAP data, link this request's reservations, rebuild the views",
)
def link_reservation(request_id: str, db: DbDep, settings: SettingsDep, actor: ActorDep) -> LinkJobResponse:
    """Starts a Link reservation job, or returns the one already queued or running for
    this request. Poll ``GET`` with the same path for its progress."""
    if not link_job.enabled(settings):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Link reservation is not available.")
    _existing_request(db, request_id, settings)
    job, created = link_job.create(db, request_id, requested_by=actor.id)
    if created:
        link_job.start_in_background(job.id, request_id)
    return _job_response(job, created=created)


@router.get(
    "/{request_id}/link-reservation",
    response_model=LinkJobResponse,
    summary="The latest Link reservation job for this request",
)
def link_reservation_status(request_id: str, db: DbDep, settings: SettingsDep) -> LinkJobResponse:
    _existing_request(db, request_id, settings)
    job = link_job.latest_for_request(db, request_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No Link reservation job for this request yet.")
    link_job.mark_abandoned_if_stale(db, job)
    return _job_response(job, created=False)


def _single(departments: list[str]) -> str | None:
    return departments[0] if len(departments) == 1 else None


def _link_note(sgtxt: str | None, request_id: str, line_no: int | None, decision: str | None) -> str | None:
    """What a reviewer should notice about one linked reservation item."""
    notes = []
    typed = line_number_note(sgtxt, request_id, line_no)
    if typed:
        notes.append(typed)
    if decision == script.NOT_NEEDED:
        notes.append("Reserved although the requester said it was not needed.")
    elif decision == script.USE_EXISTING:
        notes.append("Reserved although the requester chose the existing unit.")
    return " ".join(notes) or None


def _declarations(db: DbSession, session_ids: list[str]) -> dict[str, SessionDeclarationModel]:
    """session id -> the newest condition declaration made in it, one query for
    the request. Only the assistant writes ``session_id`` on a declaration, so
    these are the ones made on the line."""
    from app.initiatives.i8.models import RepairAttestation

    if not session_ids:
        return {}
    newest: dict[str, RepairAttestation] = {}
    for row in db.execute(
        select(RepairAttestation).where(RepairAttestation.session_id.in_(session_ids))
    ).scalars():
        current = newest.get(row.session_id)
        if current is None or (row.attested_at, row.id) > (current.attested_at, current.id):
            newest[row.session_id] = row
    return {session_id: SessionDeclarationModel.of(row) for session_id, row in newest.items()}


def _request_response(
    db: DbSession, request: AssistantRequest, *, replayed: bool = False, settings: Settings | None = None
) -> RequestResponse:
    from app.models.i13_session_link import SessionReservationLink

    request_id = request.id
    session_ids = [s.id for s in request_service.lines_of(db, request_id)]
    # First: an unreadable link table rolls the session back, which would expire what is loaded after.
    approvals = approval_view.line_approvals(db, session_ids, settings=settings)
    request = db.get(AssistantRequest, request_id) or request
    sessions = request_service.lines_of(db, request_id)
    records = request_service.line_records(db, sessions)
    names = _names([s.material_id for s in sessions])
    # Repairable lines show their declaration where an OAR line shows its
    # window and purpose (4-Nov-2026).
    declarations = _declarations(db, [s.id for s in sessions if s.flow == "i08"])

    links: dict[str, list[SessionReservationLink]] = {}
    if sessions:
        for link in db.execute(
            select(SessionReservationLink).where(SessionReservationLink.session_id.in_([s.id for s in sessions]))
        ).scalars():
            links.setdefault(link.session_id, []).append(link)

    def quantity(value) -> str | None:  # noqa: ANN001
        # The columns are Numeric(18, 3): "8.000" reads as a precision nobody
        # typed. Shown as the number it is.
        return None if value is None else format(value.normalize(), "f")

    lines = []
    for record in records:
        session: AssistantSession = record.session
        plan, suggestion, justification = record.plan, record.suggestion, record.justification
        saving = record.saving
        lines.append(
            RequestLineModel(
                line_no=session.line_no or 0,
                reference=session.reference,
                session_id=session.id,
                flow=session.flow,
                outcome=record.outcome,
                material_id=session.material_id,
                material_description=names.get(session.material_id),
                plant=session.plant,
                department=session.department,
                department_name=department_names.name_for(session.department),
                department_note=session.department_note,
                decision=record.decision,
                planned_quantity=quantity(plan.planned_quantity) if plan else None,
                suggested_quantity=quantity(suggestion.suggested_quantity) if suggestion else None,
                accepted_quantity=quantity(suggestion.accepted_quantity) if suggestion else None,
                window_start=plan.window_start if plan else None,
                window_end=plan.window_end if plan else None,
                purpose=plan.purpose if plan else None,
                justification=(
                    JustificationBriefModel(
                        kind=justification.kind,
                        reason_category=justification.reason_category,
                        free_text=justification.free_text,
                    )
                    if justification
                    else None
                ),
                saving=(
                    SavingModel(
                        required_quantity=quantity(saving.required_quantity),
                        suggested_quantity=quantity(saving.suggested_quantity),
                        final_quantity=quantity(saving.final_quantity),
                        quantity_choice=saving.quantity_choice,
                        units_saved=quantity(saving.units_saved),
                        unit_price=None if saving.unit_price is None else str(saving.unit_price),
                        currency=saving.currency,
                        value_saved=None if saving.value_saved is None else str(saving.value_saved),
                        price_note=UnitPrice(missing=saving.price_missing_reason).note,
                    )
                    if saving
                    else None
                ),
                declaration=declarations.get(session.id),
                linked_reservations=[
                    LinkedReservationModel(
                        reservation_number=l.reservation_number,
                        reservation_item=l.reservation_item,
                        material=l.material,
                        plant=l.plant,
                        source=l.source,
                        sgtxt=l.sgtxt,
                        first_seen_at=l.first_seen_at,
                        note=_link_note(l.sgtxt, request.id, session.line_no, record.decision),
                    )
                    for l in links.get(session.id, [])
                ],
                approval=approvals.by_session.get(session.id) if approvals else None,
            )
        )

    departments = request_service.departments_by_request(db, [request.id]).get(request.id, [])
    return RequestResponse(
        request_id=request.id,
        plant=request.plant,
        requested_for=request.requested_for,
        requester=request.requester,
        origin=request.origin,
        issued_at=request.issued_at,
        department=_single(departments),
        department_name=department_names.name_for(_single(departments)),
        # Every line carries the request's note; the first that has one.
        department_note=next(
            (r.session.department_note for r in records if r.session.department_note), None
        ),
        departments=departments,
        lines=lines,
        skipped=[SkippedModel(**{
            "material_id": s["materialId"], "plant": s["plant"], "kind": s["kind"], "reason": s["reason"],
        }) for s in json.loads(request.skipped or "[]")],
        replayed=replayed,
        approval_status=approvals.request_status() if approvals else None,
        sap_requests=approvals.rr_numbers if approvals else [],
    )
