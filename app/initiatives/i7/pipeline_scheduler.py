"""Nightly timer for the I07 pipeline: a full run once a QUARTER, frozen in between.

The business works from one frozen set of recommendations per quarter. The
pipeline starts in the nightly slot of each due date -- the
``I7_PIPELINE_QUARTERLY_DAY`` of every month in
``I7_PIPELINE_QUARTERLY_MONTHS``, 1 Mar / 1 Jun / 1 Sep / 1 Dec by default --
**whether or not the SAP data changed** (the rolling windows have moved on in
three months even if nothing else has), and once it has succeeded nothing
reruns it until the next due date: the run of 1 December is what every page
shows until 1 March. SAP data changing between due dates does NOT start a run;
the earlier "rebuild when the data changes" trigger has been removed.

The timer still ticks every night, because the snapshot, SAP-adoption and
report steps below are daily jobs -- only the pipeline is quarterly. It decides
**when** to run, never **how** (``pipeline.run_pipeline``: cross-instance lock,
run record, stop at the first failure).

Off by default (``I7_PIPELINE_WATCH_ENABLED``). Enabling it does not start a
run at start-up: a run starts only inside an open slot.

Slots
-----
The nightly hour ``H`` (UTC) opens slot 0. Each retry adds a slot two hours
later: ``H, H+2, H+4, ...`` -- ``I7_PIPELINE_RETRIES`` extra slots. A slot is
open for :data:`SLOT_OPEN_MINUTES` after it starts, and the check interval is
validated to be short enough that every slot sees several ticks. A slot only
controls when a run may **start**; a run already going is never stopped by a
slot closing.

Retries and catch-up
--------------------
A quarterly attempt that did not succeed -- ``failed``, ``abandoned`` (killed by a
restart), or still ``running`` (a killed run is only marked ``abandoned`` by
the next lock-holder) -- counts against the due date. After ``1 + retries``
such attempts the timer stops trying until the next due date (or a manual
run): a permanent fault must not run all night. A failed MANUAL run
("Generate new recommendations", ``app.initiatives.i7.manual_run``) never uses
up these attempts; a SUCCESSFUL one inside the catch-up window satisfies the
due date, and one before the due date does not. A due date that was missed
(the app was down, the watcher was switched on a few days late) is still run
within ``I7_PIPELINE_QUARTERLY_CATCHUP_DAYS``; after that the quarter is left
to a manual run, so switching the watcher on mid-quarter never replaces
recommendations already frozen.

Why the state is in the database, not in memory
-----------------------------------------------
Two App Service instances can both be ticking, and a restart (or a deploy)
loses a process's memory. So nothing here is held in a variable: "has the
quarter's run succeeded", "has a run started in this slot" and "how many
attempts has this due date had" are all read from ``i7_pipeline_run``.
Whoever loses the race finds the row and stands down; if both slip through,
the orchestrator's ``sp_getapplock`` lock admits exactly one and the other
gets ``PipelineBusy``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.i7_pipeline import STATUS_SUCCEEDED, PipelineRun

logger = get_logger(__name__)

#: Hours between a slot and its retry slot.
SLOT_SPACING_HOURS = 2

#: Minutes a slot stays open once it starts.
SLOT_OPEN_MINUTES = 60

#: Ceiling on the check interval, so a slot (``SLOT_OPEN_MINUTES``) always sees
#: at least two ticks.
MAX_INTERVAL_SECONDS = (SLOT_OPEN_MINUTES * 60) // 2

MIN_INTERVAL_SECONDS = 5

#: ``i7_pipeline_retries`` upper bound: the last slot must still fall within
#: the same night.
MAX_RETRIES = 4

#: What a run started on a quarterly due date records as its trigger.
QUARTERLY_TRIGGER_REASON = "quarterly"

#: ``i7_pipeline_quarterly_day`` upper bound: a day that exists in every month.
MAX_QUARTERLY_DAY = 28


class InvalidScheduleError(ValueError):
    """The scheduler settings cannot be used. The timer does not start."""


@dataclass(frozen=True)
class SchedulePolicy:
    hour_utc: int
    retries: int
    interval_seconds: int
    initial_delay_seconds: int
    snapshots_enabled: bool = False
    """Also save the monthly KPI snapshots after the night's run (``I7_KPI_SNAPSHOT_ENABLED``)."""
    quarterly_report_enabled: bool = False
    """Also generate the Quarterly Report for a quarter that has just closed (``I7_QUARTERLY_REPORT_AUTO_ENABLED``)."""
    quarterly_report_window_days: int = 7
    """Days after a quarter closes in which that generation still runs (``I7_QUARTERLY_REPORT_AUTO_WINDOW_DAYS``)."""
    monthly_report_enabled: bool = False
    """Also generate the report for a month that has just ended (``I7_MONTHLY_REPORT_AUTO_ENABLED``)."""
    monthly_report_window_days: int = 7
    """Days after a month ends in which that generation still runs (``I7_MONTHLY_REPORT_AUTO_WINDOW_DAYS``)."""
    adoption_check_enabled: bool = True
    """Also check SAP change history for recommendations handed over to SAP, once a day (``I7_ADOPTION_DAILY_CHECK_ENABLED``)."""
    quarterly_months: tuple[int, ...] = (3, 6, 9, 12)
    """The months whose ``quarterly_day`` is a due date (``I7_PIPELINE_QUARTERLY_MONTHS``)."""
    quarterly_day: int = 1
    """Day of the month of each due date (``I7_PIPELINE_QUARTERLY_DAY``)."""
    quarterly_catchup_days: int = 7
    """Days after a due date in which a missed quarterly run is still started (``I7_PIPELINE_QUARTERLY_CATCHUP_DAYS``)."""

    @classmethod
    def from_settings(cls, settings) -> "SchedulePolicy":
        """Read and validate the settings. Raises :class:`InvalidScheduleError`
        rather than guessing a value for one that is out of range."""
        hour = settings.i7_pipeline_nightly_hour_utc
        retries = settings.i7_pipeline_retries
        interval = settings.i7_pipeline_check_interval_seconds
        delay = settings.i7_pipeline_initial_delay_seconds
        problems = []
        if not 0 <= hour <= 23:
            problems.append(f"I7_PIPELINE_NIGHTLY_HOUR_UTC must be 0-23, got {hour}")
        if not 0 <= retries <= MAX_RETRIES:
            problems.append(f"I7_PIPELINE_RETRIES must be 0-{MAX_RETRIES}, got {retries}")
        if not MIN_INTERVAL_SECONDS <= interval <= MAX_INTERVAL_SECONDS:
            problems.append(
                f"I7_PIPELINE_CHECK_INTERVAL_SECONDS must be {MIN_INTERVAL_SECONDS}-"
                f"{MAX_INTERVAL_SECONDS}, got {interval}"
            )
        if delay < 0:
            problems.append(f"I7_PIPELINE_INITIAL_DELAY_SECONDS must be >= 0, got {delay}")
        report = bool(getattr(settings, "i7_quarterly_report_auto_enabled", False))
        window = getattr(settings, "i7_quarterly_report_auto_window_days", 7)
        # Only checked when the step is on: a setting for a feature that is off must not stop the pipeline watcher.
        if report and not 1 <= window <= 31:
            problems.append(f"I7_QUARTERLY_REPORT_AUTO_WINDOW_DAYS must be 1-31, got {window}")
        monthly = bool(getattr(settings, "i7_monthly_report_auto_enabled", False))
        monthly_window = getattr(settings, "i7_monthly_report_auto_window_days", 7)
        if monthly and not 1 <= monthly_window <= 31:
            problems.append(f"I7_MONTHLY_REPORT_AUTO_WINDOW_DAYS must be 1-31, got {monthly_window}")
        raw_months = getattr(settings, "i7_pipeline_quarterly_months", "3,6,9,12")
        try:
            months = tuple(sorted({int(part) for part in str(raw_months).split(",") if part.strip()}))
        except ValueError:
            months = ()
        if not months or not all(1 <= m <= 12 for m in months):
            problems.append(f"I7_PIPELINE_QUARTERLY_MONTHS must be comma-separated months 1-12, got {raw_months!r}")
        day = getattr(settings, "i7_pipeline_quarterly_day", 1)
        if not 1 <= day <= MAX_QUARTERLY_DAY:
            problems.append(f"I7_PIPELINE_QUARTERLY_DAY must be 1-{MAX_QUARTERLY_DAY}, got {day}")
        catchup = getattr(settings, "i7_pipeline_quarterly_catchup_days", 7)
        if not 1 <= catchup <= 31:
            problems.append(f"I7_PIPELINE_QUARTERLY_CATCHUP_DAYS must be 1-31, got {catchup}")
        if problems:
            raise InvalidScheduleError("; ".join(problems))
        return cls(
            hour, retries, interval, delay, bool(getattr(settings, "i7_kpi_snapshot_enabled", False)), report, window,
            monthly, monthly_window,
            adoption_check_enabled=bool(getattr(settings, "i7_adoption_daily_check_enabled", True)),
            quarterly_months=months,
            quarterly_day=day,
            quarterly_catchup_days=catchup,
        )


def open_slot(now: datetime, policy: SchedulePolicy) -> datetime | None:
    """Start of the slot open at ``now`` (UTC), or ``None``.

    Yesterday's slots are checked too, because a late slot can run past
    midnight (hour 22 with retries reaches 02:00).
    """
    if now.tzinfo is None:
        raise ValueError("open_slot needs a timezone-aware UTC time")
    today = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    for days_back in (0, 1):
        base = today - timedelta(days=days_back)
        for attempt in range(policy.retries + 1):
            start = base + timedelta(hours=policy.hour_utc + attempt * SLOT_SPACING_HOURS)
            if start <= now < start + timedelta(minutes=SLOT_OPEN_MINUTES):
                return start
    return None


def runs_started_since(session: Session, since: datetime) -> int:
    """Pipeline runs of any kind that started at or after ``since``."""
    return session.execute(
        select(func.count()).select_from(PipelineRun).where(PipelineRun.started_at >= since)
    ).scalar_one()


def latest_due_date(on: date, policy: SchedulePolicy) -> date:
    """The newest quarterly due date on or before ``on``."""
    candidates = (
        date(year, month, policy.quarterly_day)
        for year in (on.year, on.year - 1)
        for month in policy.quarterly_months
    )
    return max(due for due in candidates if due <= on)


def next_due_date(on: date, policy: SchedulePolicy) -> date:
    """The first quarterly due date strictly after ``on``."""
    candidates = (
        date(year, month, policy.quarterly_day)
        for year in (on.year, on.year + 1)
        for month in policy.quarterly_months
    )
    return min(due for due in candidates if due > on)


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def succeeded_since(session: Session, since: datetime) -> bool:
    """Whether any pipeline run that started at or after ``since`` succeeded -- quarterly OR manual.

    Deliberately any trigger: a manual run ("Generate new recommendations") that succeeded inside a due date's
    catch-up window has already produced that quarter's recommendations, so the timer does not run them again. A
    manual run BEFORE the due date started before ``since`` and does not count.
    """
    return bool(
        session.execute(
            select(func.count())
            .select_from(PipelineRun)
            .where(PipelineRun.started_at >= since, PipelineRun.status == STATUS_SUCCEEDED)
        ).scalar_one()
    )


def unsuccessful_since(session: Session, since: datetime) -> int:
    """QUARTERLY runs started at or after ``since`` that did not succeed (failed, abandoned, or still running).

    Only the quarterly timer's own attempts use up its retries: a failed manual run has its own retries
    (``app.initiatives.i7.manual_run``) and must not leave the quarter with fewer attempts.
    """
    return session.execute(
        select(func.count())
        .select_from(PipelineRun)
        .where(
            PipelineRun.started_at >= since,
            PipelineRun.status != STATUS_SUCCEEDED,
            PipelineRun.trigger_reason == QUARTERLY_TRIGGER_REASON,
        )
    ).scalar_one()


def capture_snapshots(session_factory: Callable[[], Session], now: datetime | None = None) -> str:
    """The nightly KPI-snapshot step: refresh this month's rolling reading and finalise last month's.

    Runs after the night's pipeline run, never during one (a reading taken mid-run would describe a half-built state
    and, being once a day, would hold until tomorrow). Idempotent and cheap when there is nothing to do: a month that is
    final, or already read today, is skipped without being recomputed.
    """
    from app.initiatives.i7.reporting import snapshots
    from app.models.i7_pipeline import STATUS_RUNNING

    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    with session_factory() as session:
        running = session.execute(
            select(func.count()).select_from(PipelineRun).where(PipelineRun.status == STATUS_RUNNING)
        ).scalar_one()
        if running:
            return "a pipeline run is in progress; snapshots wait"
        results = snapshots.capture_due(session, today)
    return ", ".join(f"{r.month:%Y-%m} {r.action}" for r in results) or "up to date"


def adoption_check_step() -> Callable[[Callable[[], Session], datetime | None], str]:
    """The nightly SAP-adoption step, as the argument :func:`tick` takes.

    Checks SAP's change history for every recommendation handed over to SAP and records what it finds
    (``run_daily_adoption_check``). Repeating it is harmless and cheap -- a result written today, an
    adopted one and a closed window's last verdict are all skipped -- but the slot lets this run on every tick
    for an hour, so the closure also remembers the day it last finished cleanly and does nothing more that day. A
    restart forgets that and does one cheap pass, which the skips make a no-op.
    """
    done_on: list = []

    def step(session_factory: Callable[[], Session], now: datetime | None = None) -> str:
        # Imported here: it lives with the adoption endpoints, which import a great deal.
        from app.api.i7.adoption import run_daily_adoption_check

        today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
        if done_on and done_on[0] == today:
            return "already checked today"
        summary = run_daily_adoption_check(session_factory, today)
        if summary.failed == 0:
            done_on[:] = [today]
        return str(summary)

    return step


def report_step(
    policy: SchedulePolicy, kind: str, *, generate: Callable[..., object] | None = None
) -> Callable[[Callable[[], Session], datetime | None], str]:
    """The nightly report step for one ``kind`` of period (``"quarter"`` or ``"month"``), as the argument :func:`tick`
    takes.

    It asks ``auto_generate`` whether the period that just closed has a final report and generates it if not. The one
    thing it adds is a limit on retries: a generation that FAILED is not attempted again in the same slot, so a
    permanent fault costs one attempt per slot (``H, H+2, ...``) rather than one every tick. The record of that is held
    in this closure -- a restart forgets it and tries once more, which is harmless because generation is idempotent and
    locked; nothing is written to the database for a failed attempt.
    """
    from functools import partial

    from app.initiatives.i7.reporting import auto_generate
    from app.initiatives.i7.reporting.period import MONTH, latest_closed_period

    window_days = policy.monthly_report_window_days if kind == MONTH else policy.quarterly_report_window_days
    generate = generate or partial(auto_generate.generate_due_quarterly_report, kind=kind)
    failed_in_slot: dict[str, datetime] = {}

    def step(session_factory: Callable[[], Session], now: datetime | None = None) -> str:
        moment = now or datetime.now(timezone.utc)
        slot = open_slot(moment, policy)
        period = latest_closed_period(kind, moment.astimezone(timezone.utc).date())
        if slot is not None and failed_in_slot.get(period) == slot:
            return f"{period}: FAILED earlier in the {slot:%H:%M} slot; tries again in the next"
        result = generate(session_factory, moment, window_days=window_days)
        if getattr(result, "action", None) == auto_generate.FAILED and slot is not None:
            failed_in_slot[period] = slot
        return str(result)

    return step


def quarterly_report_step(
    policy: SchedulePolicy, *, generate: Callable[..., object] | None = None
) -> Callable[[Callable[[], Session], datetime | None], str]:
    """The nightly quarterly-report step: :func:`report_step` for a quarter."""
    return report_step(policy, "quarter", generate=generate)


def monthly_report_step(
    policy: SchedulePolicy, *, generate: Callable[..., object] | None = None
) -> Callable[[Callable[[], Session], datetime | None], str]:
    """The nightly monthly-report step: :func:`report_step` for a month -- the report for a month that has just ended."""
    return report_step(policy, "month", generate=generate)


def tick(
    policy: SchedulePolicy,
    *,
    session_factory: Callable[[], Session],
    runner: Callable[[str], str],
    now: datetime | None = None,
    capture: Callable[[Callable[[], Session], datetime | None], str] | None = None,
    report: Callable[[Callable[[], Session], datetime | None], str] | None = None,
    monthly: Callable[[Callable[[], Session], datetime | None], str] | None = None,
    adoption: Callable[[Callable[[], Session], datetime | None], str] | None = None,
) -> str:
    """One look. Returns a one-line description of what it did, for the log.

    Never raises: a database blip in one tick must not end the loop. ``runner``
    is ``watch.run_now`` in production; tests pass a fake, so nothing
    here can start a real pipeline by accident.

    When the policy asks for snapshots (and a ``capture`` step is given), they are saved after the pipeline check in
    the same open slot -- on this one timer, never a second. A failed capture is logged and reported in the returned
    line; it never ends the loop or affects the pipeline.

    Likewise the monthly report (policy asks and a ``monthly`` step is given) and then the quarterly report (``report``):
    generated after the snapshots, so the period's last month is final before the report reads it. A failure is
    reported in the line and never raised, and one step failing does not stop the other.
    """
    outcome = _tick_pipeline(policy, session_factory=session_factory, runner=runner, now=now)
    if outcome == "no slot open":
        return outcome
    if capture is not None and policy.snapshots_enabled:
        try:
            outcome = f"{outcome}; snapshots: {capture(session_factory, now)}"
        except Exception as exc:  # noqa: BLE001 -- see the docstring
            logger.exception("I07 nightly: the KPI snapshot capture failed (logged in i7_kpi_snapshot_log; retried next tick)")
            outcome = f"{outcome}; snapshots failed: {type(exc).__name__}"
    if adoption is not None and policy.adoption_check_enabled:
        try:
            outcome = f"{outcome}; adoption: {adoption(session_factory, now)}"
        except Exception as exc:  # noqa: BLE001 -- see the docstring
            logger.exception("I07 nightly: the SAP adoption check failed (retried next tick)")
            outcome = f"{outcome}; adoption failed: {type(exc).__name__}"
    if monthly is not None and policy.monthly_report_enabled:
        try:
            outcome = f"{outcome}; monthly report: {monthly(session_factory, now)}"
        except Exception as exc:  # noqa: BLE001 -- see the docstring
            logger.exception("I07 nightly: the monthly report step failed (retried in the next open slot)")
            outcome = f"{outcome}; monthly report failed: {type(exc).__name__}"
    if report is not None and policy.quarterly_report_enabled:
        try:
            outcome = f"{outcome}; quarterly report: {report(session_factory, now)}"
        except Exception as exc:  # noqa: BLE001 -- see the docstring
            logger.exception("I07 nightly: the quarterly report step failed (retried in the next open slot)")
            outcome = f"{outcome}; quarterly report failed: {type(exc).__name__}"
    return outcome


def _tick_pipeline(
    policy: SchedulePolicy,
    *,
    session_factory: Callable[[], Session],
    runner: Callable[[str], str],
    now: datetime | None = None,
) -> str:
    """The pipeline half of :func:`tick`: start the quarter's run if one is due."""
    now = now or datetime.now(timezone.utc)
    slot = open_slot(now, policy)
    if slot is None:
        return "no slot open"
    return _tick_quarterly(policy, slot, session_factory=session_factory, runner=runner)


def _tick_quarterly(
    policy: SchedulePolicy,
    slot: datetime,
    *,
    session_factory: Callable[[], Session],
    runner: Callable[[str], str],
) -> str:
    """The quarterly cadence: run once per due date, then leave the results frozen until the next one.

    Whether SAP data changed is deliberately not asked: a quarterly run happens whether or not it moved, and data that
    moves between due dates does not start one. ``runner`` runs unconditionally (``watch.run_now`` in production).
    """
    from app.initiatives.i7.watch import source_fingerprint

    due_day = latest_due_date(slot.date(), policy)
    due = _midnight(due_day)
    following = next_due_date(due_day, policy)
    if slot >= due + timedelta(days=policy.quarterly_catchup_days):
        return f"no run: results frozen until the next quarterly run on {following:%d %b %Y}"

    try:
        with session_factory() as session:
            if succeeded_since(session, due):
                return (
                    f"no run: the quarterly run due {due_day:%d %b %Y} has succeeded; "
                    f"results frozen until {following:%d %b %Y}"
                )
            if runs_started_since(session, slot):
                return f"a run already started in the {slot:%H:%M} slot"
            if not source_fingerprint(session):
                return "no run: no successful load of any I07 source table yet"
            used = unsuccessful_since(session, due)
    except Exception as exc:  # noqa: BLE001 -- see tick's docstring
        logger.exception("I07 quarterly check could not read its state")
        return f"check failed: {type(exc).__name__}: {exc}"

    limit = policy.retries + 1
    if used >= limit:
        logger.error(
            "I07 quarterly: %d unsuccessful attempt(s) for the run due %s -- retries exhausted; "
            "run the pipeline by hand, or it waits for %s",
            used,
            due_day,
            following,
        )
        return f"retries exhausted ({used}/{limit} attempts for the quarterly run due {due_day:%d %b %Y})"

    logger.info(
        "I07 quarterly: starting the run due %s (attempt %d of %d); the next is due %s",
        due_day,
        used + 1,
        limit,
        following,
    )
    return runner(QUARTERLY_TRIGGER_REASON)


def run_loop(
    stop: threading.Event,
    policy: SchedulePolicy,
    *,
    session_factory: Callable[[], Session],
    runner: Callable[[str], str],
    clock: Callable[[], datetime] | None = None,
    capture: Callable[[Callable[[], Session], datetime | None], str] | None = None,
    report: Callable[[Callable[[], Session], datetime | None], str] | None = None,
    monthly: Callable[[Callable[[], Session], datetime | None], str] | None = None,
    adoption: Callable[[Callable[[], Session], datetime | None], str] | None = None,
) -> None:
    """Tick every ``policy.interval_seconds`` until ``stop`` is set.

    A run, when one starts, happens inside this thread and holds it for the
    run's length -- fine, because the thread exists for nothing else, and the
    web server's event loop never waits on it. If the process stops mid-run the
    run stops with it; staging resumes from its last saved step, and the next
    open slot starts the rest.
    """
    if stop.wait(policy.initial_delay_seconds):
        return
    while not stop.is_set():
        try:
            outcome = tick(
                policy,
                session_factory=session_factory,
                runner=runner,
                now=clock() if clock else None,
                capture=capture,
                report=report,
                monthly=monthly,
                adoption=adoption,
            )
            logger.debug("I07 nightly tick: %s", outcome)
        except Exception:  # noqa: BLE001 -- a bad tick must never end the loop
            logger.exception("I07 nightly tick failed")
        if stop.wait(policy.interval_seconds):
            break


def start(stop: threading.Event, settings) -> threading.Thread | None:
    """Start the timer thread if it is enabled and its settings are valid.

    Returns the thread, or ``None`` when disabled or invalid (an invalid
    setting is logged and the timer stays off -- it never takes the app down).
    """
    if not settings.i7_pipeline_watch_enabled:
        return None
    try:
        policy = SchedulePolicy.from_settings(settings)
    except InvalidScheduleError as exc:
        logger.error("I07 nightly pipeline NOT started: %s", exc)
        return None

    from app.core.db import get_sessionmaker
    from app.initiatives.i7.watch import run_now

    thread = threading.Thread(
        target=run_loop,
        args=(stop, policy),
        kwargs={
            "session_factory": get_sessionmaker(),
            "runner": run_now,
            "capture": capture_snapshots,
            "report": quarterly_report_step(policy) if policy.quarterly_report_enabled else None,
            "monthly": monthly_report_step(policy) if policy.monthly_report_enabled else None,
            "adoption": adoption_check_step() if policy.adoption_check_enabled else None,
        },
        name="i7-pipeline-nightly",
        daemon=True,
    )
    thread.start()
    logger.info(
        "I07 nightly pipeline watcher on: slots from %02d:00 UTC every %dh, %d retr%s, checked every %ds",
        policy.hour_utc,
        SLOT_SPACING_HOURS,
        policy.retries,
        "y" if policy.retries == 1 else "ies",
        policy.interval_seconds,
    )
    logger.info(
        "I07 pipeline: quarterly -- day %d of months %s (next due %s), results frozen in between; "
        "a missed due date is caught up within %d days",
        policy.quarterly_day,
        ",".join(str(m) for m in policy.quarterly_months),
        next_due_date(datetime.now(timezone.utc).date(), policy),
        policy.quarterly_catchup_days,
    )
    if policy.adoption_check_enabled:
        logger.info("I07 SAP adoption: change history checked once a day for recommendations handed over to SAP")
    if policy.quarterly_report_enabled:
        logger.info(
            "I07 quarterly report: generated automatically for a quarter that closed in the last %d days",
            policy.quarterly_report_window_days,
        )
    if policy.monthly_report_enabled:
        logger.info(
            "I07 monthly report: generated automatically for a month that ended in the last %d days",
            policy.monthly_report_window_days,
        )
    return thread
