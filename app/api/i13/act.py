"""W6.6 ACT API: read-only utilisation/aging over the W6.3 mart, the ACT
exception queue, requester confirmation, exception history, and the two
application operations (``detect_exceptions``/``process_escalations``) as
manual/local trigger endpoints -- no scheduler exists in this codebase yet
(see ``app.initiatives.i13.act.service``'s docstring), so this is how a
human or a script runs them today; a future Azure scheduler/job would call
the same underlying functions, not reinvent them.

Routes stay thin: every computation lives in ``app.initiatives.i13.act`` and
``app.initiatives.i13.watch_mart``. Mounted under ``/api/i13/act`` -- kept
separate from the existing ``/api/i13/watch`` (which still live-computes,
unchanged) and ``/api/i13/exceptions`` (W6.3's older, ephemeral, in-memory
exception queue) so neither pre-existing route's behaviour changes.
"""

import dataclasses
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.api.i13.deps import Actor, get_current_actor, get_data_dir, page, snapshot_or_live, with_material_names
from app.core.db import get_db
from app.initiatives.i13.act.domain import ExceptionStatus, ExceptionType
from app.initiatives.i13.act.service import (
    get_cross_plant_stock,
    submit_confirmation,
)
from app.initiatives.i13.act.state_machine import InvalidTransitionError
from app.initiatives.i13.act_exception_store import SqlExceptionRepository
from app.initiatives.i13.act_owner import cached_creator_aliases, is_object_id, notification_aliases, owner_reachable
from app.initiatives.i13.act_requester_directory import parse_requester_recipients
from app.shared import sap_user_names
from app.initiatives.i13.act_runner import run_detection, run_escalations
from app.initiatives.i13.act_stock_provider import PostgresCrossPlantStockProvider
from app.initiatives.i13.config import I13Config, get_i13_config
from app.initiatives.i13.ordering import newest_first
from app.initiatives.i13.snapshot import I13Snapshot
from app.initiatives.i13.snapshot_store.reader import SqlSnapshot
from app.initiatives.i13.watch_mart import get_watch_metric, list_watch_metrics
from app.integrations.sap.postgres_movements import PostgresMovementRepository
from app.schemas.i13 import ActExceptionCountsResponse, WatchCountsResponse, WatchMetricResponse
from app.shared.material_scope import MaterialScope
from app.schemas.i13_act import (
    ActConfirmationWithExceptionResponse,
    ActExceptionDetailResponse,
    ActExceptionEventFeedItem,
    ActExceptionEventResponse,
    ActExceptionResponse,
    CrossPlantStockResponse,
    DetectionRunRequest,
    DetectionRunResponse,
    EscalationRunRequest,
    EscalationRunResponse,
    RequesterConfirmationRequest,
    RequesterConfirmationResponse,
)

router = APIRouter(prefix="/act", tags=["i13-act"])


def _with_owner(rows: list, db: Session) -> list:
    """Fill each exception's owner fields: where the owner came from, SAP's
    name for a SAP user, and whether a notification reaches them -- the same
    aliases the notification service is given (``act_runner``)."""
    aliases = notification_aliases(
        parse_requester_recipients(get_i13_config().escalation.requester_recipients_raw),
        cached_creator_aliases(db),
    )
    for row in rows:
        owner = row.owner_requester_id
        row.owner_source = (row.evidence or {}).get("owner_source") or None
        row.owner_name = None if not owner or is_object_id(owner) else sap_user_names.name_for(owner)
        row.owner_reachable = owner_reachable(owner, aliases)
    return rows


def _repository(db: Session) -> SqlExceptionRepository:
    return SqlExceptionRepository(db)


def _parse_enum(enum_cls, raw: str | None, field_name: str):
    if raw is None:
        return None
    try:
        return enum_cls(raw.upper())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"invalid {field_name}: {raw!r}") from None


# --- Utilisation / aging (W6.3 mart, read-only) ---


@router.get("/utilisation", response_model=list[WatchMetricResponse])
@with_material_names()
def list_act_utilisation(
    response: Response,
    plant: str | None = Query(None),
    material: str | None = Query(None),
    aging_band: str | None = Query(None),
    grni: bool | None = Query(None, description="Filter by W6.3's gr_not_issued_flag"),
    acquired_vs_plan_status: str | None = Query(None),
    sort: Literal["recent", "material"] = Query(
        "recent", description="recent: last goods movement, newest first (undated last). material: by number."
    ),
    limit: int = Query(1000, ge=1, le=5000, description="See the note on pagination below."),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    snapshot: I13Snapshot | SqlSnapshot | None = Depends(snapshot_or_live),
) -> list[WatchMetricResponse]:
    """Read-only over the persisted W6.3 mart -- never recalculates months
    of cover, aging, GRNI or acquired-vs-plan (see
    ``app.initiatives.i13.watch_mart.list_watch_metrics``).

    ``limit``/``offset`` were added after the mart reached 7,184 rows against
    an OAR population of 44,394: the route had been returning the whole
    filtered set in one response, and the dashboard had been rendering it. The
    default is generous rather than small (1,000) so no existing caller loses
    data it was relying on, and the frontend discloses on screen when a
    response was capped -- an undisclosed cap reads as "that is all there is".
    """
    if isinstance(snapshot, SqlSnapshot):
        rows, total = snapshot.watch(
            plant=plant, material=material, aging_band=aging_band, grni=grni,
            acquired_vs_plan_status=acquired_vs_plan_status, oar_only=True, recent=sort == "recent",
            limit=limit, offset=offset,
        )
        response.headers["X-Total-Count"] = str(total)
        return [WatchMetricResponse.model_validate(row) for row in rows]
    if snapshot is not None:
        # The snapshot's WATCH rows, OAR only -- the same population the mart
        # held by design (oar_only=True), but complete and current.
        band = aging_band.upper() if aging_band else None
        status_filter = acquired_vs_plan_status.upper() if acquired_vs_plan_status else None
        rows = [
            m
            for m in snapshot.watch_sorted
            if m.material_scope is MaterialScope.OAR
            and (not plant or m.plant == plant)
            and (not material or m.material == material)
            and (band is None or m.aging_band.value == band)
            and (grni is None or m.gr_not_issued_flag is grni)
            and (status_filter is None or m.acquired_vs_plan_status.value == status_filter)
        ]
    else:
        rows = list_watch_metrics(
            db,
            plant=plant,
            material=material,
            aging_band=aging_band,
            gr_not_issued_flag=grni,
            acquired_vs_plan_status=acquired_vs_plan_status,
        )
    if sort == "recent":
        rows = newest_first(rows, lambda m: m.last_movement_date)
    return [WatchMetricResponse.model_validate(row) for row in page(rows, response, limit=limit, offset=offset)]


@router.get("/utilisation/counts", response_model=WatchCountsResponse)
def count_act_utilisation(
    plant: str | None = Query(None),
    material: str | None = Query(None),
    aging_band: str | None = Query(None),
    grni: bool | None = Query(None),
    acquired_vs_plan_status: str | None = Query(None),
    db: Session = Depends(get_db),
    snapshot: I13Snapshot | SqlSnapshot | None = Depends(snapshot_or_live),
) -> WatchCountsResponse:
    """OAR WATCH rows in total, by acquired-vs-plan status and by aging band,
    for the same filters as ``/utilisation`` -- the dashboard's bars and tab
    badges, without loading the rows."""
    if isinstance(snapshot, SqlSnapshot):
        return WatchCountsResponse(
            **snapshot.watch_counts(
                plant=plant, material=material, aging_band=aging_band, grni=grni,
                acquired_vs_plan_status=acquired_vs_plan_status, oar_only=True,
            )
        )
    band = aging_band.upper() if aging_band else None
    status_filter = acquired_vs_plan_status.upper() if acquired_vs_plan_status else None
    source = (
        [m for m in snapshot.watch_sorted if m.material_scope is MaterialScope.OAR]
        if snapshot is not None
        else list_watch_metrics(db, plant=plant, material=material)
    )
    rows = [
        m
        for m in source
        if (not plant or m.plant == plant)
        and (not material or m.material == material)
        and (band is None or m.aging_band.value == band)
        and (grni is None or m.gr_not_issued_flag is grni)
        and (status_filter is None or m.acquired_vs_plan_status.value == status_filter)
    ]
    return WatchCountsResponse(
        total=len(rows),
        by_acquired_vs_plan_status=dict(Counter(m.acquired_vs_plan_status.value for m in rows)),
        by_aging_band=dict(Counter(m.aging_band.value for m in rows)),
    )


@router.get("/utilisation/{material}/{plant}", response_model=WatchMetricResponse)
def get_act_utilisation(
    material: str,
    plant: str,
    db: Session = Depends(get_db),
    snapshot: I13Snapshot | SqlSnapshot | None = Depends(snapshot_or_live),
) -> WatchMetricResponse:
    if isinstance(snapshot, SqlSnapshot):
        row = snapshot.watch_row(material, plant)
    else:
        row = snapshot.watch.get((material, plant)) if snapshot is not None else get_watch_metric(db, material, plant)
    if row is None:
        raise HTTPException(status_code=404, detail="no WATCH mart row for this material/plant yet -- run the W6.3 refresh first")
    return WatchMetricResponse.model_validate(row)


# --- ACT exceptions ---


@router.get("/exceptions", response_model=list[ActExceptionResponse])
@with_material_names()
def list_act_exceptions(
    response: Response,
    plant: str | None = Query(None),
    material: str | None = Query(None),
    exception_type: str | None = Query(None, alias="type"),
    exception_status: str | None = Query(None, alias="status"),
    owner_requester_id: str | None = Query(None),
    open_only: bool = Query(False, description="Leave out closed (RESOLVED) exceptions. Ignored with a status."),
    limit: int = Query(1000, ge=1, le=5000, description="See the note on pagination below."),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> list[ActExceptionResponse]:
    """The FR-9 exception queue.

    ``limit``/``offset`` matter more here than anywhere else in I13: detection
    has raised 42,649 exceptions, and this route had no bound at all -- one
    unfiltered call serialised every one of them. The default of 1,000 is a
    readable screenful rather than a small page, and the frontend says when a
    response was capped instead of presenting a truncated queue as the queue.
    """
    repository = _repository(db)
    filters = dict(
        material=material,
        plant=plant,
        exception_type=_parse_enum(ExceptionType, exception_type, "type"),
        status=_parse_enum(ExceptionStatus, exception_status, "status"),
        owner_requester_id=owner_requester_id,
        open_only=open_only and not exception_status,
    )
    # Paged in SQL: this used to read every matching row (42,649 unfiltered)
    # and slice in Python. The total travels in X-Total-Count.
    items = repository.list(**filters, limit=limit, offset=offset)
    response.headers["X-Total-Count"] = str(repository.count(**filters))
    return _with_owner([ActExceptionResponse.model_validate(item) for item in items], db)


@router.get("/exceptions/counts", response_model=ActExceptionCountsResponse)
def count_act_exceptions(
    plant: str | None = Query(None),
    material: str | None = Query(None),
    exception_type: str | None = Query(None, alias="type"),
    open_only: bool = Query(False, description="Leave out closed (RESOLVED) exceptions."),
    db: Session = Depends(get_db),
) -> ActExceptionCountsResponse:
    """The whole queue by status, and how many have a requester to route to --
    the dashboard's exception-status bar, without loading the queue."""
    return ActExceptionCountsResponse(
        **_repository(db).counts(
            material=material, plant=plant, exception_type=_parse_enum(ExceptionType, exception_type, "type"),
            open_only=open_only,
        )
    )


@router.get("/confirmations", response_model=list[ActConfirmationWithExceptionResponse])
@with_material_names(lambda row: row.exception)
def list_act_confirmations(
    response: Response,
    plant: str | None = Query(None),
    material: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> list[ActConfirmationWithExceptionResponse]:
    """Every requester confirmation with the exception it answers, newest
    first -- one query, replacing the dashboard's list-then-detail fan-out
    (up to 33 requests) for the justification log."""
    pairs, total = _repository(db).list_confirmations(material=material, plant=plant, limit=limit, offset=offset)
    response.headers["X-Total-Count"] = str(total)
    return [
        ActConfirmationWithExceptionResponse(
            confirmation=RequesterConfirmationResponse.model_validate(confirmation),
            exception=ActExceptionResponse.model_validate(exception),
        )
        for confirmation, exception in pairs
    ]


@router.get("/exceptions/{exception_id}", response_model=ActExceptionDetailResponse)
def get_act_exception(exception_id: str, db: Session = Depends(get_db)) -> ActExceptionDetailResponse:
    repository = _repository(db)
    exception = repository.get(exception_id)
    if exception is None:
        raise HTTPException(status_code=404, detail="ACT exception not found")

    stock_provider = PostgresCrossPlantStockProvider(PostgresMovementRepository(db))
    cross_plant = get_cross_plant_stock(exception, stock_provider)
    confirmation = repository.get_confirmation(exception_id)

    return ActExceptionDetailResponse(
        **_with_owner([ActExceptionResponse.model_validate(exception)], db)[0].model_dump(),
        cross_plant_stock=[CrossPlantStockResponse.model_validate(item) for item in cross_plant],
        confirmation=RequesterConfirmationResponse.model_validate(confirmation) if confirmation else None,
    )


@router.post("/exceptions/{exception_id}/confirmation", response_model=ActExceptionResponse)
def confirm_act_exception(
    exception_id: str,
    payload: RequesterConfirmationRequest,
    actor: Actor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> ActExceptionResponse:
    """The only way a requester confirmation/justification is recorded.
    Every field is structured and validated here; there is no endpoint that
    lets a client set ``status`` directly -- state only ever changes through
    ``app.initiatives.i13.act.service``'s state-machine-validated transitions."""
    repository = _repository(db)
    try:
        updated = submit_confirmation(
            exception_id=exception_id,
            reason_category=payload.reason_category,
            free_text=payload.free_text,
            actor_id=actor.id,
            as_of_time=datetime.now(timezone.utc),
            repository=repository,
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="ACT exception not found") from None
    except InvalidTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    return ActExceptionResponse.model_validate(updated)


@router.get("/exceptions/{exception_id}/history", response_model=list[ActExceptionEventResponse])
def get_act_exception_history(exception_id: str, db: Session = Depends(get_db)) -> list[ActExceptionEventResponse]:
    repository = _repository(db)
    if repository.get(exception_id) is None:
        raise HTTPException(status_code=404, detail="ACT exception not found")
    events = repository.list_events(exception_id)
    return [ActExceptionEventResponse.model_validate(event) for event in events]


@router.get("/events", response_model=list[ActExceptionEventFeedItem])
def list_act_events(
    response: Response,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    from_ts: datetime | None = Query(None, description="Inclusive lower bound on timestamp."),
    to_ts: datetime | None = Query(None, description="Exclusive upper bound on timestamp."),
    db: Session = Depends(get_db),
) -> list[ActExceptionEventFeedItem]:
    """Every ACT event across all exceptions, newest first -- the feed an audit
    screen reads.

    The portfolio-wide sibling of ``/exceptions/{id}/history``. Over the same
    append-only table: nothing is written or recalculated. Paging and the date
    bounds happen in SQL, and the size of the whole filtered population travels
    in ``X-Total-Count`` (this module's convention: a bare array body, the total
    in a header).
    """
    events, total = _repository(db).list_all_events(
        from_ts=from_ts, to_ts=to_ts, limit=limit, offset=offset
    )
    response.headers["X-Total-Count"] = str(total)
    return [ActExceptionEventFeedItem.model_validate(event) for event in events]


# --- Detection / escalation (callable manually/locally today; a future
# Azure scheduler invokes the same two operations, unchanged) ---


@router.post("/run/detect", response_model=DetectionRunResponse)
def run_detect_exceptions(
    payload: DetectionRunRequest | None = None,
    db: Session = Depends(get_db),
    config: I13Config = Depends(get_i13_config),
    data_dir: Path = Depends(get_data_dir),
    snapshot: I13Snapshot | SqlSnapshot | None = Depends(snapshot_or_live),
) -> DetectionRunResponse:
    """Evidence gathering lives in ``app.initiatives.i13.act_runner`` -- shared
    with the assistant, which runs this scoped to one material after a capture.
    From the I13 snapshot when there is one, so GRNI evidence covers every
    material rather than the stale mart's 7,184 rows."""
    payload = payload or DetectionRunRequest()
    result = run_detection(
        db,
        config,
        data_dir,
        as_of_time=payload.as_of_time or datetime.now(timezone.utc),
        material=payload.material,
        plant=payload.plant,
        snapshot=snapshot,
    )
    db.commit()
    return DetectionRunResponse(**dataclasses.asdict(result))


@router.post("/run/escalate", response_model=EscalationRunResponse)
def run_process_escalations(
    payload: EscalationRunRequest | None = None,
    db: Session = Depends(get_db),
    config: I13Config = Depends(get_i13_config),
) -> EscalationRunResponse:
    payload = payload or EscalationRunRequest()
    as_of_time = payload.as_of_time or datetime.now(timezone.utc)

    result = run_escalations(db, config, as_of_time=as_of_time)
    db.commit()
    return EscalationRunResponse(**dataclasses.asdict(result))
