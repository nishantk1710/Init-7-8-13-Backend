"""A manual, mid-quarter I07 pipeline run: "Generate new recommendations".

An Inventory Controller may ask for a fresh set of recommendations between quarterly runs. This module decides
**whether** such a run may start and **retries** it; the run itself is the ordinary orchestrator
(``pipeline.run_pipeline_for_current_source``) -- there is no second pipeline.

What a manual run does differently, and nothing else:

* It is recorded with ``trigger_reason = "manual"``, the requester's actor id and their reason
  (``i7_pipeline_run.requested_by`` / ``request_reason``).
* Its recommendations stage also leaves alone a material-plant whose recommendation was handed to SAP and is still
  being tracked for adoption (``protect_adoption_window``). A material-plant in the approval chain (pending, adjusted,
  returned, held, approved, waiting for SAP) is already left alone by every run.
* A failed attempt is retried automatically: ``I7_MANUAL_RUN_MAX_ATTEMPTS`` attempts in all (4 = the first + 3
  retries), ``I7_MANUAL_RUN_RETRY_DELAY_SECONDS`` apart. Each attempt is its own run row (``attempt`` 1..4, retries
  pointing at the first through ``retry_of_run_id``), so every attempt and its error stay readable.

It MAY start in the nightly window (20:00-02:00 UTC = 22:00-04:00 SAST by default): the time alone is never a reason
to refuse or warn. Only when a run is ALREADY going in that window does the dialog say so ("the nightly rebuild is
running, rebuild after 04:00") -- ``nightly_warning``, which is also the refusal message then, since one run at a time
is the rule at any hour.

What it never does:

* Move the quarterly schedule. The due dates are calendar dates (``pipeline_scheduler``); a manual run before a due
  date does not satisfy it, and its failures do not use up the quarterly retries (``unsuccessful_since`` counts only
  quarterly runs). A manual run that SUCCEEDS inside a due date's catch-up window does satisfy that quarter.
* Run twice in a day: one request per UTC day. A request that could not start at all (another run held the lock)
  does not count.
* Run alongside another run: the orchestrator's lock is checked before the request is accepted, and taken by the run.

A failed run changes no recommendation: the recommendations stage writes its rows in one commit at its very end, and
an attempt that stops before it writes none.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.i7_pipeline import (
    STATUS_ABANDONED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    PipelineRun,
)

logger = get_logger(__name__)

MANUAL_TRIGGER_REASON = "manual"

#: South Africa has no daylight saving: SAST is UTC+2 all year.
SAST_OFFSET_HOURS = 2

#: The start of the ``error`` of a request that never ran (another run held the lock). It does not count towards the
#: one-request-a-day limit.
DID_NOT_START = "did not start"

#: A ``queued`` request older than this is a leftover of a stopped process, not a run about to start.
QUEUED_GRACE = timedelta(minutes=10)

#: A retry due more than this long ago is a leftover of a stopped process (its thread is gone), not a pending retry.
RETRY_GRACE = timedelta(hours=1)

#: The chain states the page shows.
STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_RETRYING = "retrying"
STATE_SUCCEEDED = "succeeded"
STATE_FAILED = "failed"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    """SQLite gives back naive datetimes; everything here is UTC."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class ManualRunConfig:
    max_attempts: int = 4
    retry_delay_seconds: int = 600
    blackout_start_hour_utc: int = 20
    blackout_end_hour_utc: int = 2
    quarterly_warning_days: int = 7

    @classmethod
    def from_settings(cls, settings) -> "ManualRunConfig":
        return cls(
            max_attempts=max(1, int(getattr(settings, "i7_manual_run_max_attempts", 4))),
            retry_delay_seconds=max(0, int(getattr(settings, "i7_manual_run_retry_delay_seconds", 600))),
            blackout_start_hour_utc=int(getattr(settings, "i7_manual_run_blackout_start_hour_utc", 20)) % 24,
            blackout_end_hour_utc=int(getattr(settings, "i7_manual_run_blackout_end_hour_utc", 2)) % 24,
            quarterly_warning_days=max(0, int(getattr(settings, "i7_manual_run_quarterly_warning_days", 7))),
        )

    def window_text(self) -> str:
        return f"{self.blackout_start_hour_utc:02d}:00-{self.blackout_end_hour_utc:02d}:00 UTC"

    def window_text_sast(self) -> str:
        """The same window in South African time (SAST, UTC+2 all year), as the business reads it."""
        start = (self.blackout_start_hour_utc + SAST_OFFSET_HOURS) % 24
        end = (self.blackout_end_hour_utc + SAST_OFFSET_HOURS) % 24
        return f"{start:02d}:00-{end:02d}:00 SAST"


def in_nightly_window(at: datetime, config: ManualRunConfig) -> bool:
    """Whether ``at`` falls in the nightly window, which wraps midnight when start > end. A warning only: a manual run
    in the window is allowed."""
    hour = at.astimezone(timezone.utc).hour
    start, end = config.blackout_start_hour_utc, config.blackout_end_hour_utc
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


class ManualRunRefused(Exception):
    """A request that may not start now. ``code`` is what the API returns; the message is for a person."""

    def __init__(self, code: str, message: str, *, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# --------------------------------------------------------------------------------------------------------------------
# Guardrails
# --------------------------------------------------------------------------------------------------------------------


def _day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


def requests_on(session: Session, day: date) -> int:
    """Manual requests (first attempts from the button) made on ``day`` (UTC), not counting one that never started."""
    start, end = _day_bounds(day)
    return session.execute(
        select(func.count())
        .select_from(PipelineRun)
        .where(
            PipelineRun.trigger_reason == MANUAL_TRIGGER_REASON,
            PipelineRun.requested_by.is_not(None),
            PipelineRun.retry_of_run_id.is_(None),
            PipelineRun.started_at >= start,
            PipelineRun.started_at < end,
            or_(PipelineRun.error.is_(None), ~PipelineRun.error.startswith(DID_NOT_START)),
        )
    ).scalar_one()


def pending_request(session: Session, now: datetime) -> PipelineRun | None:
    """A manual request that is about to start, or waiting for its retry -- both hold no lock yet."""
    rows = session.execute(
        select(PipelineRun)
        .where(
            PipelineRun.trigger_reason == MANUAL_TRIGGER_REASON,
            or_(PipelineRun.status == STATUS_QUEUED, PipelineRun.next_retry_at.is_not(None)),
        )
        .order_by(PipelineRun.id.desc())
    ).scalars().all()
    for row in rows:
        if row.status == STATUS_QUEUED and _aware(row.started_at) and _aware(row.started_at) > now - QUEUED_GRACE:
            return row
        if row.next_retry_at is not None and _aware(row.next_retry_at) > now - RETRY_GRACE:
            return row
    return None


def lock_is_free(lock_factory: Callable[[], object]) -> bool:
    """Whether no pipeline run holds the orchestrator's lock right now. Taken and released at once."""
    lock = lock_factory()
    if not lock.acquire():
        return False
    lock.release()
    return True


def why_not(session: Session, now: datetime, config: ManualRunConfig, *, lock_free: bool) -> ManualRunRefused | None:
    """The first reason a manual run may not start now, or ``None``."""
    busy_tonight = nightly_warning(session, now, config, lock_free=lock_free)
    if busy_tonight is not None:
        return ManualRunRefused("RUN_IN_PROGRESS", busy_tonight)
    if not lock_free:
        return ManualRunRefused("RUN_IN_PROGRESS", "A pipeline run is already in progress. Wait for it to finish.")
    pending = pending_request(session, now)
    if pending is not None:
        return ManualRunRefused(
            "RUN_IN_PROGRESS",
            f"A manual run (run {pending.retry_of_run_id or pending.id}) is about to start or is waiting to retry.",
        )
    if requests_on(session, now.astimezone(timezone.utc).date()):
        return ManualRunRefused(
            "DAILY_LIMIT", "A manual run has already been requested today. One manual run a day is allowed.", status=429
        )
    return None


def create_request(session: Session, *, actor_id: str, reason: str, now: datetime | None = None) -> int:
    """Write the request's run row (``queued``) and return its id, which the page polls."""
    row = PipelineRun(
        status=STATUS_QUEUED,
        trigger_reason=MANUAL_TRIGGER_REASON,
        requested_by=actor_id[:128],
        request_reason=reason.strip()[:500],
        attempt=1,
        started_at=now or _utcnow(),
        heartbeat_at=now or _utcnow(),
    )
    session.add(row)
    session.commit()
    logger.info("I07 manual run %d requested by %s", row.id, actor_id)
    return row.id


# --------------------------------------------------------------------------------------------------------------------
# Execution and retries
# --------------------------------------------------------------------------------------------------------------------


def _close_unfinished(session_factory, run_id: int, error: str, *, did_not_start: bool = False) -> None:
    """Mark an attempt failed when the orchestrator could not (it never took the row, or raised before finishing)."""
    with session_factory() as session:
        statement = update(PipelineRun).where(PipelineRun.id == run_id)
        if did_not_start:
            statement = statement.where(PipelineRun.stage_statuses.is_(None))
        else:
            statement = statement.where(PipelineRun.status.in_((STATUS_QUEUED, STATUS_RUNNING)))
        session.execute(
            statement.values(status=STATUS_FAILED, error=error[:4000], finished_at=_utcnow(), next_retry_at=None)
        )
        session.commit()


def _note_no_retry(session_factory, run_id: int, why: str) -> None:
    with session_factory() as session:
        row = session.get(PipelineRun, run_id)
        if row is not None:
            row.next_retry_at = None
            row.error = (f"{row.error}\n" if row.error else "") + f"No retry: {why}"
            session.commit()
    logger.warning("I07 manual run %d: no retry -- %s", run_id, why)


def _why_no_retry(session_factory, first_run_id: int, at: datetime, config: ManualRunConfig) -> str | None:
    """Why a failed request is not retried, or ``None``. The nightly window is not a reason: like the request, a retry
    may run in it."""
    with session_factory() as session:
        first = session.get(PipelineRun, first_run_id)
        since = _aware(first.started_at) if first is not None else None
        if since is not None:
            newer = session.execute(
                select(PipelineRun.id)
                .where(
                    PipelineRun.started_at >= since,
                    PipelineRun.status == STATUS_SUCCEEDED,
                    PipelineRun.trigger_reason != MANUAL_TRIGGER_REASON,
                )
                .limit(1)
            ).scalar_one_or_none()
            if newer is not None:
                return f"run {newer} has since rebuilt the recommendations"
    return None


def _create_retry(session_factory, first_run_id: int, attempt: int, previous_run_id: int) -> int:
    with session_factory() as session:
        first = session.get(PipelineRun, first_run_id)
        previous = session.get(PipelineRun, previous_run_id)
        if previous is not None:
            previous.next_retry_at = None
        row = PipelineRun(
            status=STATUS_QUEUED,
            trigger_reason=MANUAL_TRIGGER_REASON,
            requested_by=first.requested_by if first else None,
            request_reason=first.request_reason if first else None,
            attempt=attempt,
            retry_of_run_id=first_run_id,
            started_at=_utcnow(),
            heartbeat_at=_utcnow(),
        )
        session.add(row)
        session.commit()
        return row.id


def execute(
    first_run_id: int,
    *,
    session_factory: Callable[[], Session],
    runner: Callable[[int], object],
    config: ManualRunConfig,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] = _utcnow,
) -> str:
    """Run the request, retrying a failure, and return the final state (``succeeded`` / ``failed``).

    ``runner(run_id)`` runs the pipeline on that queued row (production: ``run_pipeline_for_current_source`` with
    ``protect_adoption_window=True``) and returns its result; it raises ``PipelineBusy`` when another run holds the
    lock. Never raises.
    """
    from app.initiatives.i7.pipeline import PipelineBusy

    run_id, attempt = first_run_id, 1
    while True:
        try:
            result = runner(run_id)
            ok = bool(getattr(result, "ok", False))
            if not ok:
                # The orchestrator finalises its own row; this only covers a runner that returned without doing so.
                _close_unfinished(session_factory, run_id, getattr(result, "error", None) or "the run did not succeed")
        except PipelineBusy:
            _close_unfinished(
                session_factory, run_id, f"{DID_NOT_START}: another I07 pipeline run held the lock", did_not_start=True
            )
            logger.info("I07 manual run %d did not start: another run holds the lock", run_id)
            return STATE_FAILED
        except Exception as exc:  # noqa: BLE001 -- recorded on the row, and the chain decides about a retry
            logger.exception("I07 manual run %d raised", run_id)
            _close_unfinished(session_factory, run_id, f"{type(exc).__name__}: {exc}")
            ok = False

        if ok:
            logger.info("I07 manual run %d succeeded (attempt %d)", run_id, attempt)
            return STATE_SUCCEEDED
        if attempt >= config.max_attempts:
            logger.error("I07 manual run %d failed on attempt %d of %d; no retries left", run_id, attempt,
                         config.max_attempts)
            return STATE_FAILED

        due = clock() + timedelta(seconds=config.retry_delay_seconds)
        why = _why_no_retry(session_factory, first_run_id, due, config)
        if why:
            _note_no_retry(session_factory, run_id, why)
            return STATE_FAILED
        with session_factory() as session:
            row = session.get(PipelineRun, run_id)
            if row is not None:
                row.next_retry_at = due
                session.commit()
        logger.warning("I07 manual run %d failed (attempt %d of %d); retrying at %s", run_id, attempt,
                       config.max_attempts, due.isoformat())
        sleep(config.retry_delay_seconds)

        why = _why_no_retry(session_factory, first_run_id, clock(), config)
        if why:
            _note_no_retry(session_factory, run_id, why)
            return STATE_FAILED
        attempt += 1
        run_id = _create_retry(session_factory, first_run_id, attempt, run_id)


def start_in_background(first_run_id: int, *, config: ManualRunConfig) -> threading.Thread:
    """Production launcher: the request's attempts run in a daemon thread, so the request returns at once."""
    from app.core.db import get_sessionmaker
    from app.initiatives.i7.pipeline import run_pipeline_for_current_source

    def runner(run_id: int):
        return run_pipeline_for_current_source(
            MANUAL_TRIGGER_REASON, run_id=run_id, protect_adoption_window=True
        )

    thread = threading.Thread(
        target=execute,
        args=(first_run_id,),
        kwargs={"session_factory": get_sessionmaker(), "runner": runner, "config": config},
        name=f"i7-manual-run-{first_run_id}",
        daemon=True,
    )
    thread.start()
    return thread


# --------------------------------------------------------------------------------------------------------------------
# Reading a request back
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Chain:
    """Every attempt of one manual request, oldest first, and where it stands."""

    attempts: list[PipelineRun]
    state: str
    max_attempts: int

    @property
    def first(self) -> PipelineRun:
        return self.attempts[0]

    @property
    def latest(self) -> PipelineRun:
        return self.attempts[-1]


def chain_for(session: Session, row: PipelineRun, config: ManualRunConfig) -> Chain | None:
    """The request ``row`` belongs to (it may be any of its attempts), or ``None`` for a run not made by the button."""
    if row.requested_by is None:
        return None
    first = session.get(PipelineRun, row.retry_of_run_id) if row.retry_of_run_id else row
    if first is None:
        first = row
    retries = session.execute(
        select(PipelineRun).where(PipelineRun.retry_of_run_id == first.id).order_by(PipelineRun.id)
    ).scalars().all()
    attempts = [first, *retries]
    latest = attempts[-1]
    if latest.status == STATUS_QUEUED:
        state = STATE_QUEUED
    elif latest.status == STATUS_RUNNING:
        state = STATE_RUNNING
    elif latest.status == STATUS_SUCCEEDED:
        state = STATE_SUCCEEDED
    elif latest.next_retry_at is not None and latest.status in (STATUS_FAILED, STATUS_ABANDONED):
        state = STATE_RETRYING
    else:
        state = STATE_FAILED
    return Chain(attempts=attempts, state=state, max_attempts=max(config.max_attempts, len(attempts)))


# --------------------------------------------------------------------------------------------------------------------
# The confirmation dialog
# --------------------------------------------------------------------------------------------------------------------

_NEWEST_STATUS_COUNTS = text(
    """
    SELECT r.status, COUNT(*)
    FROM i7_recommendation r
    JOIN (
        SELECT MAX(id) AS id
        FROM i7_recommendation
        WHERE status <> 'SUPERSEDED'
        GROUP BY sap_material_number, sap_plant_code
    ) newest ON newest.id = r.id
    GROUP BY r.status
    """
)

#: How the protected material-plants are grouped in the dialog. Every status here is in ``PROTECTED_STATUSES``.
PROTECTED_GROUPS: dict[str, tuple[str, ...]] = {
    "pending_approval": ("PENDING_APPROVAL", "ADJUSTED"),
    "returned": ("SENT_BACK",),
    "held": ("HELD",),
    "approved_awaiting_sap": ("APPROVED", "SAP_EXECUTION_PENDING"),
}


@dataclass
class Preview:
    last_successful_run_at: datetime | None
    next_quarterly_run_on: date | None
    days_until_next_quarterly: int | None
    quarterly_warning: str | None
    counts_for_current_quarter: bool
    nightly_warning: str | None
    eligible_material_plants: int
    protected_material_plants: int
    protected_breakdown: dict[str, int] = field(default_factory=dict)
    refusal: ManualRunRefused | None = None


def nightly_warning(session: Session, now: datetime, config: ManualRunConfig, *, lock_free: bool) -> str | None:
    """The dialog's message when a run is ALREADY going in the nightly window; ``None`` at any other time, including
    a quiet night -- the window alone never warns."""
    if not in_nightly_window(now, config):
        return None
    if lock_free and pending_request(session, now) is None:
        return None
    start, end = config.window_text_sast().removesuffix(" SAST").split("-")
    return (
        f"The nightly rebuild is running ({start} to {end} SAST). You can rebuild after {end} SAST, once it has finished."
    )


def preview(
    session: Session,
    *,
    now: datetime,
    config: ManualRunConfig,
    schedule,
    lock_free: bool,
    window_days: int | None,
) -> Preview:
    """What the confirmation dialog shows. ``schedule`` is the quarterly ``SchedulePolicy`` (``None`` when its
    settings are invalid -- the dialog then shows no next date rather than a guessed one)."""
    from app.initiatives.i7.pipeline_scheduler import latest_due_date, next_due_date, succeeded_since
    from app.initiatives.i7.recommendations.repository import load_adoption_window_material_plants
    from app.initiatives.i7.recommendations.types import PROTECTED_STATUSES

    today = now.astimezone(timezone.utc).date()
    last_success = session.execute(
        select(func.max(PipelineRun.finished_at)).where(PipelineRun.status == STATUS_SUCCEEDED)
    ).scalar_one_or_none()

    following = days = warning = None
    counts_for_quarter = False
    if schedule is not None:
        following = next_due_date(today, schedule)
        days = (following - today).days
        if days <= config.quarterly_warning_days:
            warning = (
                f"The automatic quarterly run on {following:%d %b %Y} is {days} day{'s' if days != 1 else ''} away. "
                "It will rebuild the recommendations again."
            )
        due = latest_due_date(today, schedule)
        due_start = datetime(due.year, due.month, due.day, tzinfo=timezone.utc)
        if today < due + timedelta(days=schedule.quarterly_catchup_days) and not succeeded_since(session, due_start):
            counts_for_quarter = True

    by_status = {status: count for status, count in session.execute(_NEWEST_STATUS_COUNTS).all()}
    total = sum(by_status.values())
    protected_statuses = {str(status) for status in PROTECTED_STATUSES}
    breakdown = {
        group: sum(by_status.get(status, 0) for status in statuses) for group, statuses in PROTECTED_GROUPS.items()
    }
    # Any protected status not named in a group still counts, under its own name.
    for status in protected_statuses - {s for statuses in PROTECTED_GROUPS.values() for s in statuses}:
        if by_status.get(status):
            breakdown[status.lower()] = by_status[status]
    breakdown["in_sap_adoption"] = len(load_adoption_window_material_plants(session, today, window_days))
    protected = sum(breakdown.values())

    return Preview(
        last_successful_run_at=_aware(last_success),
        next_quarterly_run_on=following,
        days_until_next_quarterly=days,
        quarterly_warning=warning,
        counts_for_current_quarter=counts_for_quarter,
        nightly_warning=nightly_warning(session, now, config, lock_free=lock_free),
        eligible_material_plants=max(total - protected, 0),
        protected_material_plants=protected,
        protected_breakdown=breakdown,
        refusal=why_not(session, now, config, lock_free=lock_free),
    )
