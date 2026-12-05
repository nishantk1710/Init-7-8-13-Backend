"""I07 pipeline-run status, and the one way to start a run from the page.

Lists and reads ``i7_pipeline_run`` exactly as the orchestrator wrote it. A GET
never triggers work. The only write is ``POST /pipeline-runs`` -- "Generate new
recommendations": an Inventory Controller's manual, mid-quarter run of the same
pipeline, guarded and retried by ``app.initiatives.i7.manual_run``. It returns
at once (202) with the run id to poll; the run happens in the background.

Mounted at ``/pipeline-runs``, not under ``/runs``: ``runs.py`` owns
``/runs/{run_type}/{run_id}``, and a sibling ``/runs/pipeline`` would be
matched by it with ``run_type="pipeline"`` -- a 422 on an enum that does not
include it. A distinct prefix avoids the collision rather than depending on
registration order to resolve it.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.i7.actor import Actor, get_i7_actor
from app.api.i7.deps import get_session
from app.core.config import get_settings
from app.core.security import CurrentUser, Roles, require_roles
from app.initiatives.i7 import manual_run
from app.models.i7_pipeline import PipelineRun
from app.schemas.i7.errors import ApiError, not_found
from app.schemas.i7.pipeline_runs import (
    ManualRunAccepted,
    ManualRunAttempt,
    ManualRunChain,
    ManualRunPreview,
    ManualRunRequest,
    PipelineRunDetail,
    PipelineRunListResponse,
    PipelineRunSummary,
    PipelineStage,
    ProtectedBreakdown,
)

router = APIRouter(tags=["i7-pipeline-runs"])


#: Who may press "Generate new recommendations".
MANUAL_RUN_ROLES: tuple[str, ...] = (Roles.INVENTORY_CONTROLLER,)


def get_manual_run_config() -> manual_run.ManualRunConfig:
    return manual_run.ManualRunConfig.from_settings(get_settings())


def get_pipeline_lock_factory() -> Callable[[], object]:
    """The orchestrator's own lock, so "is a run in progress" has the same answer the run itself will get."""
    from app.ingest.scheduler import _Lock
    from app.initiatives.i7.pipeline import LOCK_NAME

    return lambda: _Lock(LOCK_NAME)


def get_manual_run_launcher() -> Callable[[int, manual_run.ManualRunConfig], object]:
    """Starts the request's attempts in the background. Replaced in tests."""
    return lambda run_id, config: manual_run.start_in_background(run_id, config=config)


def get_clock() -> Callable[[], datetime]:
    return lambda: datetime.now(timezone.utc)


def _schedule_policy():
    """The quarterly timer's settings, or ``None`` when they are invalid (the dialog then shows no next date)."""
    from app.initiatives.i7.pipeline_scheduler import InvalidScheduleError, SchedulePolicy

    try:
        return SchedulePolicy.from_settings(get_settings())
    except InvalidScheduleError:
        return None


def _stages(row: PipelineRun) -> list[PipelineStage]:
    """``"staging=succeeded;features=failed"`` back into objects.

    Stored as text because ``app/models/base.py`` allows only portable
    constructs -- no JSONB -- and six fixed keys did not justify a child table.
    Parsed here rather than in the model so the storage form stays the model's
    business and the API shape stays the API's.
    """
    raw = (row.stage_statuses or "").strip()
    if not raw:
        return []
    stages = []
    for part in raw.split(";"):
        name, _, status = part.partition("=")
        if name and status:
            stages.append(PipelineStage(name=name, status=status))
    return stages


def _to_summary(row: PipelineRun) -> PipelineRunSummary:
    return PipelineRunSummary(
        run_id=row.id,
        status=row.status,
        trigger_reason=row.trigger_reason,
        failed_stage=row.failed_stage,
        started_at=row.started_at,
        finished_at=row.finished_at,
        requested_by=row.requested_by,
        attempt=row.attempt,
    )


@router.get(
    "/pipeline-runs/manual-preview",
    response_model=ManualRunPreview,
    summary="What a manual run would do now",
    description="For the 'Generate new recommendations' confirmation dialog: the last successful run, the next "
    "quarterly run, how many material-plants would be regenerated and how many are protected (in approval, returned, "
    "held, approved and waiting for SAP, or still tracked for SAP adoption), and whether a run may start now. "
    "Read-only.",
)
def manual_run_preview(
    session: Annotated[Session, Depends(get_session)],
    config: Annotated[manual_run.ManualRunConfig, Depends(get_manual_run_config)],
    lock_factory: Annotated[Callable[[], object], Depends(get_pipeline_lock_factory)],
    clock: Annotated[Callable[[], datetime], Depends(get_clock)],
) -> ManualRunPreview:
    from app.initiatives.i7.policy import PolicyDocument

    result = manual_run.preview(
        session,
        now=clock(),
        config=config,
        schedule=_schedule_policy(),
        lock_free=manual_run.lock_is_free(lock_factory),
        window_days=PolicyDocument().adoption.monitoring_window_days,
    )
    refusal = result.refusal
    return ManualRunPreview(
        last_successful_run_at=result.last_successful_run_at,
        next_quarterly_run_on=result.next_quarterly_run_on,
        days_until_next_quarterly=result.days_until_next_quarterly,
        quarterly_warning=result.quarterly_warning,
        counts_for_current_quarter=result.counts_for_current_quarter,
        eligible_material_plants=result.eligible_material_plants,
        protected_material_plants=result.protected_material_plants,
        protected_breakdown=ProtectedBreakdown(
            **{key: value for key, value in result.protected_breakdown.items() if key in ProtectedBreakdown.model_fields}
        ),
        can_start=refusal is None,
        blocked_code=refusal.code if refusal else None,
        blocked_reason=refusal.message if refusal else None,
        max_attempts=config.max_attempts,
        nightly_window=config.window_text(),
        nightly_warning=result.nightly_warning,
    )


@router.post(
    "/pipeline-runs",
    response_model=ManualRunAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Generate new recommendations (manual run)",
    description="Starts the I07 pipeline now, in the background, for an Inventory Controller. Recorded as a manual "
    "run with the caller and the reason. Material-plants in approval, returned, held, approved and waiting for SAP, "
    "or still tracked for SAP adoption keep their recommendation. A failed attempt is retried automatically. "
    "Refused (409) while another run is in progress, and (429) after one manual run today. Allowed in the nightly "
    "window (the preview warns about it). Never changes the quarterly schedule.",
    responses={
        403: {"description": "The caller is not an Inventory Controller"},
        409: {"description": "A run is in progress"},
        429: {"description": "A manual run was already requested today"},
    },
)
def start_manual_run(
    body: ManualRunRequest,
    _user: Annotated[CurrentUser, Depends(require_roles(*MANUAL_RUN_ROLES))],
    actor: Annotated[Actor, Depends(get_i7_actor)],
    session: Annotated[Session, Depends(get_session)],
    config: Annotated[manual_run.ManualRunConfig, Depends(get_manual_run_config)],
    lock_factory: Annotated[Callable[[], object], Depends(get_pipeline_lock_factory)],
    launcher: Annotated[Callable[[int, manual_run.ManualRunConfig], object], Depends(get_manual_run_launcher)],
    clock: Annotated[Callable[[], datetime], Depends(get_clock)],
) -> ManualRunAccepted:
    reason = body.reason.strip()
    if not reason:
        raise ApiError(422, "REASON_REQUIRED", "A reason is required for a manual run.")
    now = clock()
    refusal = manual_run.why_not(session, now, config, lock_free=manual_run.lock_is_free(lock_factory))
    if refusal is not None:
        raise ApiError(refusal.status, refusal.code, refusal.message)
    run_id = manual_run.create_request(session, actor_id=actor.id, reason=reason, now=now)
    launcher(run_id, config)
    return ManualRunAccepted(run_id=run_id, state=manual_run.STATE_QUEUED, max_attempts=config.max_attempts)


@router.get(
    "/pipeline-runs",
    response_model=PipelineRunListResponse,
    summary="List I07 pipeline runs",
    description="The most recent end-to-end pipeline executions, newest first. "
    "Read-only -- lists existing rows, never triggers a run.",
)
def list_pipeline_runs(
    session: Annotated[Session, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=100, description="Most recent runs")] = 20,
) -> PipelineRunListResponse:
    rows = session.execute(
        select(PipelineRun).order_by(PipelineRun.id.desc()).limit(limit)
    ).scalars().all()
    return PipelineRunListResponse(items=[_to_summary(row) for row in rows])


@router.get(
    "/pipeline-runs/latest",
    response_model=PipelineRunDetail,
    summary="Get the most recent I07 pipeline run",
    description="The newest run whatever its state -- running, succeeded, "
    "failed or abandoned. Declared before /{run_id} so 'latest' is never "
    "parsed as an id.",
    responses={404: {"description": "No pipeline run has been recorded"}},
)
def latest_pipeline_run(
    session: Annotated[Session, Depends(get_session)],
    config: Annotated[manual_run.ManualRunConfig, Depends(get_manual_run_config)],
) -> PipelineRunDetail:
    row = session.execute(
        select(PipelineRun).order_by(PipelineRun.id.desc()).limit(1)
    ).scalars().first()
    if row is None:
        raise not_found(
            "PIPELINE_RUN_NOT_FOUND", "No pipeline run has been recorded."
        )
    return _to_detail(row, _manual_chain(session, row, config))


@router.get(
    "/pipeline-runs/{run_id}",
    response_model=PipelineRunDetail,
    summary="Get one I07 pipeline run",
    responses={404: {"description": "Run not found"}},
)
def get_pipeline_run(
    run_id: int,
    session: Annotated[Session, Depends(get_session)],
    config: Annotated[manual_run.ManualRunConfig, Depends(get_manual_run_config)],
) -> PipelineRunDetail:
    row = session.get(PipelineRun, run_id)
    if row is None:
        raise not_found(
            "PIPELINE_RUN_NOT_FOUND", "Pipeline run was not found.", run_id=run_id
        )
    return _to_detail(row, _manual_chain(session, row, config))


def _manual_chain(
    session: Session, row: PipelineRun, config: manual_run.ManualRunConfig
) -> ManualRunChain | None:
    chain = manual_run.chain_for(session, row, config)
    if chain is None:
        return None
    latest = chain.latest
    return ManualRunChain(
        state=chain.state,
        request_run_id=chain.first.id,
        latest_run_id=latest.id,
        attempts_made=len(chain.attempts),
        max_attempts=chain.max_attempts,
        requested_by=chain.first.requested_by,
        request_reason=chain.first.request_reason,
        next_retry_at=latest.next_retry_at,
        latest_stages=_stages(latest),
        attempts=[
            ManualRunAttempt(
                run_id=attempt.id,
                attempt=attempt.attempt or index,
                status=attempt.status,
                failed_stage=attempt.failed_stage,
                error=attempt.error,
                started_at=attempt.started_at,
                finished_at=attempt.finished_at,
            )
            for index, attempt in enumerate(chain.attempts, start=1)
        ],
    )


def _to_detail(row: PipelineRun, manual: ManualRunChain | None = None) -> PipelineRunDetail:
    return PipelineRunDetail(
        run_id=row.id,
        status=row.status,
        trigger_reason=row.trigger_reason,
        stages=_stages(row),
        failed_stage=row.failed_stage,
        error=row.error,
        source_fingerprint=row.source_fingerprint,
        snapshot_complete=row.snapshot_complete,
        staging_run_id=row.staging_run_id,
        feature_run_id=row.feature_run_id,
        forecast_run_id=row.forecast_run_id,
        inventory_run_id=row.inventory_run_id,
        oar_run_id=row.oar_run_id,
        recommendations_written=row.recommendations_written,
        started_at=row.started_at,
        finished_at=row.finished_at,
        heartbeat_at=row.heartbeat_at,
        requested_by=row.requested_by,
        request_reason=row.request_reason,
        attempt=row.attempt,
        retry_of_run_id=row.retry_of_run_id,
        next_retry_at=row.next_retry_at,
        manual=manual,
    )
