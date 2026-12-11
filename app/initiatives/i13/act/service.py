"""W6.6 ACT application services: ``detect_exceptions``, ``process_escalations``
and ``submit_confirmation``.

Callable independently of any scheduler (FastAPI routes and tests both call
these directly) -- see ``app/api/i13/act.py`` for the manual/local trigger
endpoints and this package's ``__init__.py`` for why nothing here imports
SQLAlchemy, an Azure SDK or a notification-provider SDK. Every dependency is
one of the ``ports.py`` Protocols, injected by the caller.

The platform stays read-only toward SAP: nothing in this module issues
stock, transfers stock, cancels a reservation, changes OAR category/MRP
parameters, or writes back to SAP. Cross-plant stock context
(``get_cross_plant_stock``) is informational only.

Reuses W6.2's ``ReservationLedgerEntry``/``ConsumptionPlan`` (never
re-stitches the ledger).

**Dedup rule** (see ``state_machine.py``'s docstring for the state-machine
half of this): each exception type's business key is the smallest identity
that correctly names one unresolved condition --

* ``PLAN_BREACH`` -- the consumption plan's ``plan_id`` (one breach per
  plan).
* ``NO_PLAN`` / ``NOT_ISSUED_30_DAYS`` -- ``(reservation_number,
  reservation_item)``, the natural grain of a W6.2 ``ReservationLedgerEntry``.
  (``NO_PLAN_GRNI`` used the same key; retired 5-Nov-2026,
  :func:`retire_no_plan_grni`.)
* ``QUANTITY_OVERRIDE`` -- the assistant's session id (one per request line);
  for the older quantity-suggestion API, ``(reservation_number,
  reservation_item)``. Raised only once the decision has a reservation in SAP
  (25-Nov-2026).

A detection run is idempotent against ``ExceptionRepository.upsert`` keyed
on this id: run 1 creates, run 2 against the same still-unresolved condition
reuses the same row (and routes it if a requester has since become
resolvable), and a ``RESOLVED`` exception is never reopened by a later run
against the same key -- only a genuinely new business key (e.g. a new plan,
a new reservation) creates a new exception record.

Where the owner comes from, and why there are two sources
----------------------------------------------------------
An exception with no owner routes to nobody and escalates to nobody, so
FR-9's whole second half is dead for it. The owner used to come from
``ConsumptionPlan.requester`` alone -- and a ``NO_PLAN`` exception, by
definition, has no plan. Every one of them was therefore unowned, which is
how 42,649 exceptions came to sit unrouted.

So the owner is resolved in two steps, in descending order of authority:

1. ``plan.requester`` -- the person who actually spoke to the assistant.
   Unchanged, and still preferred wherever it exists.
2. ``requester_by_reservation`` -- W6.4's attribution, resolved from
   ``RESB.WEMPF`` for roughly four reservations in five.

The second is passed in already resolved: this function still does no I/O
of its own. W6.4's conflict rule travels with
it -- where RESB and the plan name different people, it yields *no* entry
rather than a guess, so an AMBIGUOUS attribution leaves the exception unowned.
That is deliberate. An exception routed to the wrong named person is worse
than one routed to nobody, because somebody answers it.

Since 11 Dec 2026 the reservation's SAP creator (RKPF-USNAM) comes before
both, for assistant and Non-AI reservations alike, and a reservation with no
owner at all goes straight to the plant's HOD (``app.initiatives.i13
.act_owner`` has the whole order). A waiting exception whose owner changes is
handed over with a fresh response window (``OWNER_CHANGED``).
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import quote

from app.initiatives.i13.act.detection import (
    build_exception_id,
    classify_no_plan_reason,
    detect_plan_breach,
    NotIssuedBasis,
    detect_not_issued,
    detect_quantity_override,
    quantity_override_business_key,
)
from app.initiatives.i13.act.domain import (
    NoPlanReason,
    ActException,
    AssigneeType,
    CrossPlantStockInfo,
    EventType,
    ExceptionEvent,
    ExceptionStatus,
    ExceptionType,
    NotificationAttempt,
    NotificationChannel,
    NotificationIntent,
    NotificationOutcome,
    NotificationResult,
    QuantityDecisionRecord,
    RequesterConfirmation,
    RoutingStatus,
)
from app.initiatives.i13.act.ports import (
    CrossPlantStockProvider,
    EscalationRecipientProvider,
    ExceptionRepository,
    NotificationPort,
)
from app.initiatives.i13.act.state_machine import validate_transition
from app.initiatives.i13.act_owner import (
    OwnerSource,
    assistant_requester,
    is_placeholder_requester,
    sap_creator,
    source_rank,
)
from app.integrations.notifications.templates import (
    EXCEPTION_ESCALATED,
    EXCEPTION_REMINDER,
    EXCEPTION_RESPONSE_REQUIRED,
)
from app.initiatives.i13.models import ReservationLedgerEntry
from app.initiatives.i13.plans import ConsumptionPlan, PlanMatcher, PlanSource
from app.shared.material_scope import MaterialScope

_AUTO_RESOLVABLE_STATUSES = frozenset(
    {ExceptionStatus.OPEN, ExceptionStatus.AWAITING_REQUESTER, ExceptionStatus.ESCALATED}
)


def has_reservation_key(entry: ReservationLedgerEntry) -> bool:
    """Whether a ledger entry carries the reservation number and item that
    the Non-AI and 30-day exceptions are keyed on. A line with either missing
    is skipped by those two rules rather than crashing the run."""
    return bool(entry.reservation_number) and bool(entry.reservation_item)


@dataclass(frozen=True)
class DetectionRunResult:
    as_of_time: datetime
    created: int
    reused: int
    resolved: int
    routed: int
    #: Waiting exceptions handed to a different owner (``OWNER_CHANGED``).
    reassigned: int = 0
    #: Exceptions with no owner at all, sent straight to the plant's HOD.
    to_hod: int = 0


@dataclass(frozen=True)
class EscalationRunResult:
    as_of_time: datetime
    escalated: int
    routing_pending: int


def _transition(
    exception: ActException,
    to_status: ExceptionStatus,
    *,
    repository: ExceptionRepository,
    as_of_time: datetime,
    actor_id: str | None,
    actor_type: str,
    event_type: EventType,
    metadata: dict[str, str] | None = None,
    **field_updates: object,
) -> ActException:
    validate_transition(exception.status, to_status)
    updated = dataclasses.replace(exception, status=to_status, updated_at=as_of_time, **field_updates)
    repository.upsert(updated)
    repository.append_event(
        ExceptionEvent(
            exception_id=exception.exception_id,
            event_type=event_type,
            from_status=exception.status,
            to_status=to_status,
            actor_id=actor_id,
            actor_type=actor_type,
            timestamp=as_of_time,
            metadata=metadata or {},
        )
    )
    return updated


#: The frontend page that lists these exceptions; notifications link to it.
EXCEPTION_PAGE = "/oar-utilization/aging-exceptions"


#: What the requester is asked, word for word, in the "Confirm Exception" notification.
REQUESTER_QUESTION = "Why was this material not consumed as planned, in your own words."


def exception_link(exception: ActException) -> str:
    """The Procurement Exceptions page narrowed to this exception's material and plant.

    The page filters on exactly these two query parameters, so the link opens the material's own
    exceptions instead of the whole list.
    """
    return f"{EXCEPTION_PAGE}?material={quote(exception.material, safe='')}&plant={quote(exception.plant, safe='')}"


def _details(exception: ActException) -> list[str]:
    """The lines both messages share: what the exception is, in business terms. ``Material:`` stays a
    ``Label: value`` line, which is how the inbox picks the material out as the reference."""
    return [
        f"Material: {exception.material}",
        f"Plant: {exception.plant}",
        f"Exception: {exception.reason or '-'}",
        f"Exception code: {exception.exception_type.value}",
    ]


def _requester_message(exception: ActException) -> str:
    """Asked of the person who requested the reservation: confirm, and say why."""
    return "\n".join([*_details(exception), REQUESTER_QUESTION])


def _requester_name(exception: ActException) -> str | None:
    """The requester as a person would read it. An Entra object id is not a name, so it is left out."""
    who = (exception.owner_requester_id or "").strip()
    if not who:
        return None
    try:
        uuid.UUID(who)
    except ValueError:
        return who
    return None


def _hod_message(exception: ActException, as_of_time: datetime) -> str:
    """Told to the HOD once the requester's time is up: still pending, and the requester has not responded."""
    waited = max(0, (as_of_time - exception.detected_at).days)
    lines = [
        "This exception is still pending: the requester has not confirmed it or given an explanation.",
        *_details(exception),
    ]
    requester = _requester_name(exception)
    if requester:
        lines.append(f"Requester: {requester}")
    lines.append(f"Detected: {exception.detected_at:%d %b %Y} ({waited} {'day' if waited == 1 else 'days'} ago)")
    lines.append("Action required: please follow up with the requester.")
    return "\n".join(lines)


def _notify(
    repository: ExceptionRepository,
    notification_port: NotificationPort,
    exception: ActException,
    channel: NotificationChannel,
    recipient: str | None,
    *,
    subject: str,
    body: str,
    as_of_time: datetime,
    event_type: str | None = None,
    extra_metadata: Mapping[str, str] | None = None,
) -> None:
    """Notification delivery never corrupts the exception's already-persisted
    state transition: the transition happens (and is committed to the
    repository) before this is called, and any exception raised by the
    notification adapter itself is caught and recorded as a failed attempt
    rather than propagated."""
    intent = NotificationIntent(
        exception_id=exception.exception_id,
        channel=channel,
        recipient=recipient,
        subject=subject,
        body=body,
        plant=exception.plant,
        entity_type="EXCEPTION",
        module="I13",
        event_type=event_type,
        action_path=exception_link(exception),
    )
    try:
        result = notification_port.send(intent)
    except Exception as exc:  # adapter failure must not corrupt exception state
        result = NotificationResult(outcome=NotificationOutcome.FAILED, detail=f"notification adapter raised: {exc}")

    repository.record_notification(
        NotificationAttempt(
            exception_id=exception.exception_id,
            channel=channel,
            recipient=recipient,
            outcome=result.outcome,
            detail=result.detail,
            attempted_at=as_of_time,
        )
    )
    event_type = EventType.NOTIFICATION_FAILED if result.outcome == NotificationOutcome.FAILED else EventType.NOTIFICATION_SENT
    repository.append_event(
        ExceptionEvent(
            exception_id=exception.exception_id,
            event_type=event_type,
            from_status=exception.status,
            to_status=exception.status,
            actor_id=None,
            actor_type="SYSTEM",
            timestamp=as_of_time,
            metadata={
                "channel": channel.value, "recipient": recipient or "", "outcome": result.outcome.value,
                "detail": result.detail, **(extra_metadata or {}),
            },
        )
    )


def _with_owner_source(exception: ActException, owner_source: str | None) -> dict[str, str]:
    """The exception's evidence, saying where its owner came from."""
    if not owner_source:
        return exception.evidence
    return {**exception.evidence, "owner_source": owner_source}


def _route_to_requester(
    exception: ActException,
    requester_id: str,
    response_period: timedelta,
    as_of_time: datetime,
    repository: ExceptionRepository,
    notification_port: NotificationPort,
    owner_source: str | None = None,
) -> ActException:
    updated = _transition(
        exception,
        ExceptionStatus.AWAITING_REQUESTER,
        repository=repository,
        as_of_time=as_of_time,
        actor_id=None,
        actor_type="SYSTEM",
        event_type=EventType.ROUTED_TO_REQUESTER,
        metadata={"requester_id": requester_id, **({"owner_source": owner_source} if owner_source else {})},
        owner_requester_id=requester_id,
        requester_due_at=as_of_time + response_period,
        current_assignee_type=AssigneeType.REQUESTER,
        current_assignee_id=requester_id,
        routing_status=RoutingStatus.RESOLVED,
        evidence=_with_owner_source(exception, owner_source),
    )
    subject = "Confirm Exception"
    body = _requester_message(updated)
    for channel in (NotificationChannel.PLATFORM_QUEUE, NotificationChannel.EMAIL):
        _notify(repository, notification_port, updated, channel, requester_id, subject=subject, body=body, as_of_time=as_of_time, event_type=EXCEPTION_RESPONSE_REQUIRED)
    return updated


def _reassign(
    exception: ActException,
    owner: str,
    owner_source: str | None,
    response_period: timedelta,
    as_of_time: datetime,
    repository: ExceptionRepository,
    notification_port: NotificationPort,
) -> ActException:
    """Hand a waiting exception to a different owner: a fresh response window
    from today, so nobody inherits an overdue question, and the new owner is
    asked as the first one was. Not a status change (it stays
    AWAITING_REQUESTER), so it is audited as OWNER_CHANGED directly."""
    updated = dataclasses.replace(
        exception,
        owner_requester_id=owner,
        requester_due_at=as_of_time + response_period,
        current_assignee_type=AssigneeType.REQUESTER,
        current_assignee_id=owner,
        routing_status=RoutingStatus.RESOLVED,
        evidence=_with_owner_source(exception, owner_source),
        updated_at=as_of_time,
    )
    repository.upsert(updated)
    repository.append_event(
        ExceptionEvent(
            exception_id=exception.exception_id,
            event_type=EventType.OWNER_CHANGED,
            from_status=exception.status,
            to_status=exception.status,
            actor_id=None,
            actor_type="SYSTEM",
            timestamp=as_of_time,
            metadata={
                "from_owner": exception.owner_requester_id or "",
                "to_owner": owner,
                "owner_source": owner_source or "",
            },
        )
    )
    body = _requester_message(updated)
    for channel in (NotificationChannel.PLATFORM_QUEUE, NotificationChannel.EMAIL):
        _notify(
            repository, notification_port, updated, channel, owner, subject="Confirm Exception", body=body,
            as_of_time=as_of_time, event_type=EXCEPTION_RESPONSE_REQUIRED,
        )
    return updated


def _ownerless_hod_message(exception: ActException) -> str:
    return "\n".join([
        "Nobody could be identified in SAP to answer this exception: the reservation has no creator or goods "
        "recipient that can be asked.",
        *_details(exception),
        "Action required: please review it, or tell the platform team who should own it.",
    ])


def _escalate_ownerless(
    exception: ActException,
    provider: EscalationRecipientProvider,
    as_of_time: datetime,
    repository: ExceptionRepository,
    notification_port: NotificationPort,
) -> bool:
    """Send an exception nobody owns straight to the plant's HOD (11 Dec 2026).
    Without a HOD for the plant it is left OPEN, as before -- an owner found by
    a later run still routes it then. Returns whether it went."""
    hod_id = provider.get_hod(material=exception.material, plant=exception.plant, requester_id=None)
    if not hod_id:
        return False
    updated = _transition(
        exception,
        ExceptionStatus.ESCALATED,
        repository=repository,
        as_of_time=as_of_time,
        actor_id=None,
        actor_type="SYSTEM",
        event_type=EventType.ESCALATED_TO_HOD,
        metadata={"hod_id": hod_id, "reason": "no owner in SAP"},
        escalated_at=as_of_time,
        current_assignee_type=AssigneeType.HOD,
        current_assignee_id=hod_id,
        routing_status=RoutingStatus.RESOLVED,
        evidence=_with_owner_source(exception, OwnerSource.NONE.value),
    )
    body = _ownerless_hod_message(updated)
    for channel in (NotificationChannel.PLATFORM_QUEUE, NotificationChannel.EMAIL):
        _notify(
            repository, notification_port, updated, channel, hod_id,
            subject="Exception With No Owner – Action Required", body=body, as_of_time=as_of_time,
            event_type=EXCEPTION_ESCALATED,
        )
    return True


def _apply_detection(
    *,
    exception_id: str,
    condition_holds: bool,
    exception_type: ExceptionType,
    material: str,
    plant: str,
    reservation_number: str | None,
    reservation_item: str | None,
    session_id: str | None,
    ledger_entry_id: str | None,
    owner_requester_id: str | None,
    reason: str,
    evidence: dict[str, str],
    as_of_time: datetime,
    response_period: timedelta,
    repository: ExceptionRepository,
    notification_port: NotificationPort,
    route: bool = True,
    owner_source: str | None = None,
    escalation_recipient_provider: EscalationRecipientProvider | None = None,
    tally: dict[str, int] | None = None,
) -> tuple[int, int, int, int]:
    """One exception type's evaluation against one business key. Returns
    ``(created, reused, resolved, routed)`` counts. See this module's
    docstring for the dedup/reopen rule this implements.

    ``route=False`` records the exception without sending it to its owner:
    nobody is asked, notified or given a due date (QUANTITY_OVERRIDE, whose
    reason is already on file -- see :func:`_confirm_recorded_override`).

    ``owner_source`` says where ``owner_requester_id`` came from
    (:class:`act_owner.OwnerSource`), kept in the evidence. A waiting
    exception is handed to a new owner only from a source at least as strong
    (:func:`_reassign`). With ``escalation_recipient_provider``, an exception
    with no owner goes to the plant's HOD (:func:`_escalate_ownerless`);
    without it, it waits OPEN as before. ``tally`` counts both."""
    tally = tally if tally is not None else {}
    existing = repository.get(exception_id)

    if not condition_holds:
        if existing is not None and existing.status in _AUTO_RESOLVABLE_STATUSES:
            _transition(
                existing,
                ExceptionStatus.RESOLVED,
                repository=repository,
                as_of_time=as_of_time,
                actor_id=None,
                actor_type="SYSTEM",
                event_type=EventType.RESOLVED,
                metadata={"reason": "condition no longer applies"},
                resolved_at=as_of_time,
            )
            return (0, 0, 1, 0)
        return (0, 0, 0, 0)

    if existing is None:
        new_exception = ActException(
            exception_id=exception_id,
            exception_type=exception_type,
            status=ExceptionStatus.OPEN,
            material=material,
            plant=plant,
            reservation_number=reservation_number,
            reservation_item=reservation_item,
            session_id=session_id,
            ledger_entry_id=ledger_entry_id,
            owner_requester_id=owner_requester_id,
            detected_at=as_of_time,
            requester_due_at=None,
            escalated_at=None,
            resolved_at=None,
            current_assignee_type=None,
            current_assignee_id=None,
            routing_status=None,
            reason=reason,
            evidence={**evidence, "owner_source": owner_source} if owner_requester_id and owner_source else evidence,
            created_at=as_of_time,
            updated_at=as_of_time,
        )
        repository.upsert(new_exception)
        repository.append_event(
            ExceptionEvent(
                exception_id=exception_id,
                event_type=EventType.DETECTED,
                from_status=None,
                to_status=ExceptionStatus.OPEN,
                actor_id=None,
                actor_type="SYSTEM",
                timestamp=as_of_time,
                metadata={"reason": reason},
            )
        )
        routed = 0
        if owner_requester_id and route:
            _route_to_requester(
                new_exception, owner_requester_id, response_period, as_of_time, repository, notification_port,
                owner_source,
            )
            routed = 1
        elif route and escalation_recipient_provider is not None and _escalate_ownerless(
            new_exception, escalation_recipient_provider, as_of_time, repository, notification_port
        ):
            tally["to_hod"] = tally.get("to_hod", 0) + 1
        return (1, 0, 0, routed)

    if existing.status == ExceptionStatus.RESOLVED:
        # Dedup rule: never reopen a resolved exception for the same
        # business key.
        return (0, 1, 0, 0)

    routed = 0
    if not route:
        return (0, 1, 0, 0)
    # An owner saved as the not-signed-in placeholder (before 11 Dec 2026) is
    # nobody: a real owner takes over whatever their source, and with none the
    # exception goes to the HOD rather than waiting out its deadline on nobody.
    held_by_nobody = is_placeholder_requester(existing.owner_requester_id)
    if existing.status is ExceptionStatus.OPEN:
        if owner_requester_id and owner_requester_id != existing.owner_requester_id:
            with_owner = dataclasses.replace(existing, owner_requester_id=owner_requester_id)
            _route_to_requester(
                with_owner, owner_requester_id, response_period, as_of_time, repository, notification_port,
                owner_source,
            )
            routed = 1
        elif (
            not owner_requester_id
            and held_by_nobody
            and escalation_recipient_provider is not None
            and _escalate_ownerless(existing, escalation_recipient_provider, as_of_time, repository, notification_port)
        ):
            tally["to_hod"] = tally.get("to_hod", 0) + 1
    elif existing.status is ExceptionStatus.AWAITING_REQUESTER and not owner_requester_id:
        if (
            held_by_nobody
            and escalation_recipient_provider is not None
            and _escalate_ownerless(existing, escalation_recipient_provider, as_of_time, repository, notification_port)
        ):
            tally["to_hod"] = tally.get("to_hod", 0) + 1
    elif existing.status is ExceptionStatus.AWAITING_REQUESTER:
        held_source = existing.evidence.get("owner_source")
        if owner_requester_id != existing.owner_requester_id:
            if held_by_nobody or source_rank(owner_source) >= source_rank(held_source):
                _reassign(
                    existing, owner_requester_id, owner_source, response_period, as_of_time, repository,
                    notification_port,
                )
                tally["reassigned"] = tally.get("reassigned", 0) + 1
        elif owner_source and held_source != owner_source:
            # Same person, now known by where they came from: recorded quietly.
            repository.upsert(dataclasses.replace(existing, evidence=_with_owner_source(existing, owner_source)))
    return (0, 1, 0, routed)


def _fill_override_reservation(
    exception_id: str, record: QuantityDecisionRecord, repository: ExceptionRepository
) -> None:
    """Show the reservation on an override raised before it was linked.

    Overrides were raised at submit until 25-Nov-2026, with no reservation. The
    one kept for a request line whose reservation SAP has since linked gets it
    filled in, so the Exceptions screen shows which reservation it is."""
    existing = repository.get(exception_id)
    if existing is None or existing.reservation_number or not record.reservation_linked:
        return
    repository.upsert(
        dataclasses.replace(
            existing, reservation_number=record.reservation_number, reservation_item=record.reservation_item
        )
    )


def _confirm_recorded_override(
    exception_id: str,
    record: QuantityDecisionRecord,
    *,
    as_of_time: datetime,
    repository: ExceptionRepository,
) -> bool:
    """Confirm a QUANTITY_OVERRIDE with the reason recorded with the decision.

    The override is shown on the Exceptions screen so it can be counted, but
    there is nothing to ask anyone: the reason given in the assistant *is* the
    requester's confirmation. The state machine only confirms from
    AWAITING_REQUESTER, so an OPEN one is first assigned to its owner --
    audited, but with no notification and no due date, so it can never be
    escalated -- and confirmed in the same run. One already waiting (raised
    before 4-Nov-2026, when overrides were still sent out) is confirmed as it
    stands. Without a recorded reason it stays as it is. Returns whether it
    confirmed one.
    """
    if not record.override_reason_category:
        return False
    exception = repository.get(exception_id)
    if exception is None or exception.status not in (ExceptionStatus.OPEN, ExceptionStatus.AWAITING_REQUESTER):
        return False
    owner = exception.owner_requester_id or record.requester_id
    if exception.status is ExceptionStatus.OPEN:
        _transition(
            exception,
            ExceptionStatus.AWAITING_REQUESTER,
            repository=repository,
            as_of_time=as_of_time,
            actor_id=None,
            actor_type="SYSTEM",
            event_type=EventType.ROUTED_TO_REQUESTER,
            metadata={"requester_id": owner or "", "notified": "false", "note": "reason already recorded in the assistant"},
            owner_requester_id=owner,
            requester_due_at=None,
            current_assignee_type=AssigneeType.REQUESTER if owner else None,
            current_assignee_id=owner,
            routing_status=RoutingStatus.RESOLVED if owner else None,
        )
    submit_confirmation(
        exception_id=exception_id,
        reason_category=record.override_reason_category,
        free_text=record.override_free_text or "",
        actor_id=owner or "ASSISTANT",
        as_of_time=as_of_time,
        repository=repository,
    )
    return True


def _detect_not_issued(
    ledger_entries: Sequence[ReservationLedgerEntry],
    matcher: PlanMatcher,
    *,
    as_of_time: datetime,
    threshold_days: int,
    final_issued: Collection[tuple[str, str]],
    owner_for,
    response_period: timedelta,
    created_by_reservation: Mapping[tuple[str, str], date] = {},
    repository: ExceptionRepository,
    notification_port: NotificationPort,
    escalation_recipient_provider: EscalationRecipientProvider | None = None,
    tally: dict[str, int] | None = None,
) -> tuple[int, int, int, int]:
    """NOT_ISSUED_30_DAYS, one per reservation item of an assistant request line.

    Only an OAR reservation whose item text links it to an assistant plan
    (``PlanMatcher``: the R-ID or S-ID, nothing else) -- a Non-AI reservation
    is NO_PLAN's, and its unused stock shows on the 30-day GR-not-issued tab.
    Items already holding one are evaluated too, so an exception whose link
    has since gone (the R-ID removed, the material no longer OAR) is resolved
    rather than left open.

    With nothing received, an item is measured from its plan's window start,
    no earlier than the day SAP made the reservation (``created_by_reservation``,
    RESB-CRDAT); SAP's requirement date only where the plan has no window
    (:func:`detection.detect_not_issued`).
    """
    by_item: dict[tuple[str, str], list[ReservationLedgerEntry]] = {}
    for entry in ledger_entries:
        if not has_reservation_key(entry):
            continue
        by_item.setdefault((entry.reservation_number, entry.reservation_item), []).append(entry)
    held = {
        (exception.reservation_number, exception.reservation_item)
        for exception in repository.list(exception_type=ExceptionType.NOT_ISSUED_30_DAYS)
        if exception.status is not ExceptionStatus.RESOLVED
    }

    created = reused = resolved = routed = 0
    for key, entries in by_item.items():
        first = entries[0]
        plan = matcher.plan_for(first)
        linked = (
            plan is not None and plan.source is PlanSource.CAPTURED and first.material_scope is MaterialScope.OAR
        )
        if not linked and key not in held:
            continue
        finding = (
            detect_not_issued(
                entries,
                as_of=as_of_time.date(),
                threshold_days=threshold_days,
                final_issued=key in final_issued,
                planned_start=plan.planned_use_date,
                created_on=created_by_reservation.get(key) or first.created_on,
            )
            if linked
            else None
        )
        evidence = {"reservation_number": key[0], "reservation_item": key[1]}
        reason = "n/a"
        if finding is not None:
            evidence.update(basis=finding.basis.value, since=str(finding.since), days=str(finding.days))
            reason = {
                NotIssuedBasis.RECEIVED: f"Received {finding.since} for this reservation, nothing issued after {finding.days} days",
                NotIssuedBasis.PLANNED: f"Planned use from {finding.since}, nothing issued after {finding.days} days",
            }.get(finding.basis, f"Required by {finding.since}, nothing issued after {finding.days} days")
        owner, source = owner_for(plan, key[0], key[1], first.created_by) if plan is not None else (None, None)
        c, r, res, rt = _apply_detection(
            exception_id=build_exception_id("NOT_ISSUED_30_DAYS", *key),
            condition_holds=finding is not None,
            exception_type=ExceptionType.NOT_ISSUED_30_DAYS,
            material=first.material,
            plant=first.plant,
            reservation_number=key[0],
            reservation_item=key[1],
            session_id=plan.session_id if plan is not None else None,
            ledger_entry_id=first.ledger_id,
            owner_requester_id=owner,
            owner_source=source,
            reason=reason,
            evidence=evidence,
            as_of_time=as_of_time,
            response_period=response_period,
            repository=repository,
            notification_port=notification_port,
            escalation_recipient_provider=escalation_recipient_provider,
            tally=tally,
        )
        created += c
        reused += r
        resolved += res
        routed += rt
    return created, reused, resolved, routed


def retire_no_plan_grni(*, as_of_time: datetime, repository: ExceptionRepository) -> int:
    """Resolve every NO_PLAN_GRNI exception still open (retired 5-Nov-2026).

    Detection no longer raises the type, so nothing else would ever close the
    ones already stored. Audited like any other resolution; idempotent, so
    every run may call it. Returns how many it resolved.
    """
    count = 0
    for exception in repository.list(exception_type=ExceptionType.NO_PLAN_GRNI):
        if exception.status is ExceptionStatus.RESOLVED:
            continue
        _transition(
            exception,
            ExceptionStatus.RESOLVED,
            repository=repository,
            as_of_time=as_of_time,
            actor_id=None,
            actor_type="SYSTEM",
            event_type=EventType.RESOLVED,
            metadata={"reason": "exception type retired 5-Nov-2026 (Non-AI + 30 days not issued)"},
            resolved_at=as_of_time,
        )
        count += 1
    return count


def detect_exceptions(
    as_of_time: datetime,
    *,
    ledger_entries: Sequence[ReservationLedgerEntry],
    plans: Sequence[ConsumptionPlan],
    repository: ExceptionRepository,
    notification_port: NotificationPort,
    plan_breach_grace_days: int,
    requester_response_days: int,
    quantity_decision_records: Sequence[QuantityDecisionRecord] = (),
    requester_by_reservation: Mapping[tuple[str, str], str] = {},
    no_plan_reason_by_reservation: Mapping[tuple[str, str], NoPlanReason] = {},
    requester_by_session: Mapping[str, str] = {},
    types: Collection[ExceptionType] | None = None,
    not_issued_days: int = 30,
    final_issued: Collection[tuple[str, str]] = frozenset(),
    no_plan_eligible: Collection[tuple[str, str]] | None = None,
    created_by_reservation: Mapping[tuple[str, str], date] = {},
    system_users: Collection[str] = (),
    escalation_recipient_provider: EscalationRecipientProvider | None = None,
) -> DetectionRunResult:
    """Run PLAN_BREACH, NO_PLAN, NOT_ISSUED_30_DAYS and QUANTITY_OVERRIDE
    detection for the given already-fetched evidence, and persist/update/resolve
    exceptions accordingly. Fetching ``ledger_entries``/``plans``/
    ``requester_by_reservation`` (from W6.2/W6.4/CAPTURE) is the caller's job -- this function does no I/O of its own
    beyond the injected ports, so it is trivially unit-testable and callable
    from a route, a script, or a future scheduler without any change.

    ``requester_by_reservation`` maps ``(reservation_number,
    reservation_item)`` to the requester W6.4 resolved from ``RESB.WEMPF``.
    Defaulting it to empty keeps every existing caller and test working
    unchanged, and reproduces exactly the old behaviour: plan requester only.

    ``requester_by_session`` maps a session id to the person named in the assistant's Requester box,
    where an administrator has said who that name stands for (``I13_REQUESTER_RECIPIENTS``). A
    PLAN_BREACH whose plan came from such a session is owned by that person instead of the plan's
    recorded requester (the person who operated the assistant). Empty keeps the old behaviour.

    ``types`` limits the run to those exception types (``I13_DETECTION_TYPES``
    on the scheduled runs); ``None`` is every type. A type left out is not
    evaluated at all, so its existing exceptions are neither created nor
    resolved by this run -- they stay exactly as they were.

    ``not_issued_days`` is NOT_ISSUED_30_DAYS's threshold, and ``final_issued``
    the reservation items SAP has closed for further issues (RESB-KZEAR),
    which it never chases (:func:`detection.detect_not_issued`).

    ``no_plan_eligible`` is the reservation items NO_PLAN may be raised for --
    those made since the assistant's go-live (``I13_ASSISTANT_GO_LIVE_DATE``,
    :func:`app.initiatives.i13.act_runner.no_plan_eligible`). Anything older was
    reserved before the assistant existed and is not a breach; an open NO_PLAN
    on one is resolved. ``None`` is every reservation item.

    ``created_by_reservation`` is the day SAP made each reservation (RESB-CRDAT),
    where known: NOT_ISSUED_30_DAYS never measures a planned window from before it.

    ``system_users`` are SAP user-ID patterns (``I13_SYSTEM_USERS``) that never
    own an exception as its creator. With ``escalation_recipient_provider``, an
    exception nobody owns goes straight to the plant's HOD; without it (the
    default, and every older caller) it waits OPEN as before.
    """

    def wanted(exception_type: ExceptionType) -> bool:
        return types is None or exception_type in types

    # Planned Consumption Overdue is raised the day after the plan's window
    # ends (18-Nov-2026). The grace period is no longer a wait before raising
    # it: it is how long the requester has to answer -- reminded every few days
    # (:func:`send_requester_reminders`) -- before it goes to the HOD.
    breach_response_period = timedelta(days=plan_breach_grace_days)
    response_period = timedelta(days=requester_response_days)
    created = reused = resolved = routed = 0
    tally: dict[str, int] = {}

    def owner_for(
        plan: ConsumptionPlan | None,
        reservation_number: str | None,
        reservation_item: str | None,
        creator: str | None = None,
    ) -> tuple[str | None, str | None]:
        """The owner to route to, and where they came from
        (:class:`act_owner.OwnerSource`): the reservation's SAP creator
        (RKPF-USNAM) unless it is a system account; else, for an assistant
        reservation, the requester the assistant recorded -- the person named
        in its Requester box when known (``requester_by_session``), else the
        plan's; else the goods recipient (W6.4, RESB-WEMPF).

        ``(None, None)`` when nobody is known, which is a real answer: never a
        guess. The exception then goes to the plant's HOD when a provider is
        given, else waits OPEN for a later run (``_apply_detection``).
        """
        who = sap_creator(creator, system_users)
        if who:
            return who, OwnerSource.SAP_CREATOR.value
        if plan is not None:
            # The not-signed-in placeholder is nobody: skipped, like a blank one.
            named = requester_by_session.get(plan.session_id) if plan.session_id else None
            requester = assistant_requester(named, plan.requester)
            if requester:
                return requester, OwnerSource.ASSISTANT.value
        if reservation_number is None or reservation_item is None:
            return None, None
        recipient = requester_by_reservation.get((reservation_number, reservation_item))
        return (recipient, OwnerSource.GOODS_RECIPIENT.value) if recipient else (None, None)

    # Reference plans match reservations by number, captured plans by the
    # reservations their ID is typed on; an unlinked captured plan matches none
    # (PlanMatcher), so it can breach and never clears another's NO_PLAN.
    matcher = PlanMatcher(list(plans), list(ledger_entries))

    for plan in plans if wanted(ExceptionType.PLAN_BREACH) else ():
        entries = matcher.entries_for(plan)
        # The window's last day counts in full: raised from the next day on, as the
        # dashboard's Overdue marker and the snapshot's queue count it.
        breached = detect_plan_breach(plan, entries, as_of_time=as_of_time, grace_period=timedelta(days=1))
        owner, source = owner_for(
            plan, plan.reservation_number, plan.reservation_item, entries[0].created_by if entries else None
        )
        c, r, res, rt = _apply_detection(
            exception_id=build_exception_id("PLAN_BREACH", plan.plan_id),
            condition_holds=breached,
            exception_type=ExceptionType.PLAN_BREACH,
            material=plan.material,
            plant=plan.plant,
            # An unlinked captured plan has no reservation yet; "" is not one.
            reservation_number=plan.reservation_number or None,
            reservation_item=plan.reservation_item or None,
            session_id=plan.session_id,
            ledger_entry_id=entries[0].ledger_id if entries else None,
            # The reservation's SAP creator first; with none (an unlinked plan,
            # or a system account), the assistant's requester (owner_for).
            owner_requester_id=owner,
            owner_source=source,
            reason=(
                f"Planned consumption overdue: consumption plan {plan.plan_id}'s window ended "
                f"{plan.breach_reference_date} with no goods issue evidence"
            ),
            evidence={"plan_id": plan.plan_id, "planned_use_date": str(plan.breach_reference_date)},
            as_of_time=as_of_time,
            response_period=breach_response_period,
            repository=repository,
            notification_port=notification_port,
            escalation_recipient_provider=escalation_recipient_provider,
            tally=tally,
        )
        created += c
        reused += r
        resolved += res
        routed += rt

    for entry in ledger_entries if wanted(ExceptionType.NO_PLAN) else ():
        if entry.material_scope is not MaterialScope.OAR:
            continue
        if not has_reservation_key(entry):
            # No reservation number or item: not "a reservation made without
            # the assistant", and nothing to key its exception ID on. Before
            # 25-Nov-2026 build_exception_id joined a None here, raised a
            # TypeError and the whole nightly run saved nothing (22-25 Nov).
            continue
        plan = matcher.plan_for(entry)
        no_plan_reason = classify_no_plan_reason(plan)
        if plan is None:
            # What the reservation's item text (SGTXT) says, when known: a
            # mistyped or foreign session ID, or a real session that never
            # captured a plan, is a different finding from no ID at all.
            no_plan_reason = no_plan_reason_by_reservation.get(
                (entry.reservation_number, entry.reservation_item), no_plan_reason
            )
        if entry.reservation_deleted:
            # RESB.XLOEK: not a live demand. Clearing the reason makes NO_PLAN's
            # condition false, so an exception raised before the deletion is
            # resolved by this run rather than left open.
            no_plan_reason = None
        if no_plan_eligible is not None and (entry.reservation_number, entry.reservation_item) not in no_plan_eligible:
            # Reserved before the assistant's go-live: nobody could have used it.
            no_plan_reason = None

        evidence: dict[str, str] = {
            "reservation_number": entry.reservation_number,
            "reservation_item": entry.reservation_item,
        }
        if no_plan_reason is not None:
            evidence["no_plan_reason"] = no_plan_reason.value

        owner, source = owner_for(plan, entry.reservation_number, entry.reservation_item, entry.created_by)
        c, r, res, rt = _apply_detection(
            exception_id=build_exception_id("NO_PLAN", entry.reservation_number, entry.reservation_item),
            condition_holds=no_plan_reason is not None,
            exception_type=ExceptionType.NO_PLAN,
            material=entry.material,
            plant=entry.plant,
            reservation_number=entry.reservation_number,
            reservation_item=entry.reservation_item,
            session_id=plan.session_id if plan else None,
            ledger_entry_id=entry.ledger_id,
            # A NO_PLAN exception has no plan by definition: its owner is the
            # reservation's SAP creator, else its goods recipient (W6.4).
            owner_requester_id=owner,
            owner_source=source,
            reason=f"OAR reservation has no valid plan/session ({no_plan_reason.value if no_plan_reason else 'n/a'})",
            evidence=evidence,
            as_of_time=as_of_time,
            response_period=response_period,
            repository=repository,
            notification_port=notification_port,
            escalation_recipient_provider=escalation_recipient_provider,
            tally=tally,
        )
        created += c
        reused += r
        resolved += res
        routed += rt

    if wanted(ExceptionType.NOT_ISSUED_30_DAYS):
        c, r, res, rt = _detect_not_issued(
            ledger_entries,
            matcher,
            as_of_time=as_of_time,
            threshold_days=not_issued_days,
            final_issued=final_issued,
            # The SAP creator first, then the assistant's requester, as for a breach.
            owner_for=owner_for,
            response_period=response_period,
            repository=repository,
            notification_port=notification_port,
            created_by_reservation=created_by_reservation,
            escalation_recipient_provider=escalation_recipient_provider,
            tally=tally,
        )
        created += c
        reused += r
        resolved += res
        routed += rt

    for record in quantity_decision_records if wanted(ExceptionType.QUANTITY_OVERRIDE) else ():
        if not record.reservation_linked:
            # 25-Nov-2026: like every other exception, an override counts only
            # once SAP has its reservation (the request ID in SGTXT). Until then
            # it is left alone -- not raised, and an existing one is not closed,
            # since a closed exception never reopens when the link appears.
            continue
        evaluation = detect_quantity_override(record)
        evidence = {
            "requested_quantity": str(record.requested_quantity),
            "suggested_quantity": (str(record.suggested_quantity) if record.suggested_quantity is not None else "SOURCE_UNAVAILABLE"),
            "variance": str(evaluation.variance) if evaluation.variance is not None else "NOT_APPLICABLE",
        }
        if record.suggestion_reason:
            evidence["suggestion_reason"] = record.suggestion_reason
        if record.override_justification:
            evidence["override_justification"] = record.override_justification

        c, r, res, rt = _apply_detection(
            exception_id=build_exception_id("QUANTITY_OVERRIDE", quantity_override_business_key(record)),
            condition_holds=evaluation.available and evaluation.override,
            exception_type=ExceptionType.QUANTITY_OVERRIDE,
            material=record.material,
            plant=record.plant,
            reservation_number=record.reservation_number,
            reservation_item=record.reservation_item,
            session_id=record.session_id,
            ledger_entry_id=None,
            # W7.4 already carries the requester on the decision record -- the
            # person who chose the quantity. Falls back to W6.4 only where the
            # suggestion was recorded without one.
            owner_requester_id=(
                assistant_requester(record.requester_id)
                or owner_for(None, record.reservation_number, record.reservation_item)[0]
            ),
            owner_source=(
                OwnerSource.ASSISTANT.value
                if assistant_requester(record.requester_id)
                else owner_for(None, record.reservation_number, record.reservation_item)[1]
            ),
            reason="Requester-confirmed quantity differs from the system suggestion",
            evidence=evidence,
            as_of_time=as_of_time,
            response_period=response_period,
            repository=repository,
            notification_port=notification_port,
            # Nothing to ask: the assistant does not let a requester keep more
            # than the suggestion without a reason, and that reason is the
            # confirmation. So no "Confirm Exception", no due date, no HOD.
            route=False,
        )
        created += c
        reused += r
        resolved += res
        routed += rt
        _fill_override_reservation(
            build_exception_id("QUANTITY_OVERRIDE", quantity_override_business_key(record)), record, repository
        )
        if evaluation.available and evaluation.override:
            _confirm_recorded_override(
                build_exception_id("QUANTITY_OVERRIDE", quantity_override_business_key(record)),
                record,
                as_of_time=as_of_time,
                repository=repository,
            )

    return DetectionRunResult(
        as_of_time=as_of_time, created=created, reused=reused, resolved=resolved, routed=routed,
        reassigned=tally.get("reassigned", 0), to_hod=tally.get("to_hod", 0),
    )


#: Which exception types are reminded. Only Planned Consumption Overdue: the
#: others keep the response period they always had, with no reminder.
REMINDED_TYPES = frozenset({ExceptionType.PLAN_BREACH})


@dataclass(frozen=True)
class ReminderRunResult:
    as_of_time: datetime
    reminded: int


def send_requester_reminders(
    as_of_time: datetime,
    *,
    repository: ExceptionRepository,
    notification_port: NotificationPort,
    every_days: int,
) -> ReminderRunResult:
    """Remind the requester of every Planned Consumption Overdue still waiting
    for them, every ``every_days`` after it was sent to them, until it is
    answered, clears (the material is issued -- detection resolves it) or its
    ``requester_due_at`` passes and :func:`process_escalations` takes it to the
    HOD. With 14 days and every 3, that is reminders on days 3, 6, 9 and 12.

    Idempotent: reminder ``n`` is recorded on the notification events
    (``metadata["reminder"]``) and never sent twice, so running this every
    scheduler tick, or twice in a day, sends nothing extra. A run that missed
    days sends one reminder (the latest due), not a burst.
    """
    reminded = 0
    if every_days <= 0:
        return ReminderRunResult(as_of_time=as_of_time, reminded=0)
    for exception_type in sorted(REMINDED_TYPES, key=lambda t: t.value):
        for exception in repository.list(exception_type=exception_type, status=ExceptionStatus.AWAITING_REQUESTER):
            recipient = exception.current_assignee_id or exception.owner_requester_id
            if not recipient or exception.requester_due_at is None or as_of_time >= exception.requester_due_at:
                continue
            events = repository.list_events(exception.exception_id)
            # From when the current owner was asked: routed, or handed over
            # (OWNER_CHANGED restarts the count, and the reminders with it).
            routed_at = max(
                (
                    e.timestamp
                    for e in events
                    if e.event_type in (EventType.ROUTED_TO_REQUESTER, EventType.OWNER_CHANGED)
                ),
                default=None,
            )
            if routed_at is None:
                continue
            number = (as_of_time - routed_at).days // every_days
            if number < 1:
                continue
            already = {e.metadata.get("reminder") for e in events if e.metadata and e.timestamp >= routed_at}
            if str(number) in already:
                continue
            body = "\n".join([
                *_details(exception),
                f"Reminder {number}: nobody has answered this yet. "
                f"It goes to your HOD on {exception.requester_due_at:%d %b %Y}.",
                REQUESTER_QUESTION,
            ])
            for channel in (NotificationChannel.PLATFORM_QUEUE, NotificationChannel.EMAIL):
                _notify(
                    repository, notification_port, exception, channel, recipient,
                    subject="Reminder: Confirm Exception", body=body, as_of_time=as_of_time,
                    event_type=EXCEPTION_REMINDER, extra_metadata={"reminder": str(number)},
                )
            reminded += 1
    return ReminderRunResult(as_of_time=as_of_time, reminded=reminded)


def process_escalations(
    as_of_time: datetime,
    *,
    repository: ExceptionRepository,
    escalation_recipient_provider: EscalationRecipientProvider,
    notification_port: NotificationPort,
    limit: int | None = None,
    plants: Collection[str] | None = None,
) -> EscalationRunResult:
    """Escalate every ``AWAITING_REQUESTER`` exception whose
    ``requester_due_at`` has passed. The exception's status moves to
    ``ESCALATED`` either way -- that is the workflow milestone ("this is now
    overdue and needs HOD attention"); whether a real HOD identity was found
    is tracked separately in ``routing_status``/``current_assignee_id`` so a
    routing failure is visible without ever inventing a recipient (FRS
    §11/W6.6 instruction: never fabricate a routing target).

    ``limit`` and ``plants`` only narrow *which* overdue exceptions this run takes --
    the oldest overdue first, at most ``limit``, only at those plants. Each one is then
    escalated by exactly the same rules. Left out, every overdue exception is taken, as
    before (the manual ``POST /run/escalate`` does that)."""
    escalated = routing_pending = 0
    if limit is None and plants is None:
        due = [
            exc
            for exc in repository.list(status=ExceptionStatus.AWAITING_REQUESTER)
            if exc.requester_due_at is not None and as_of_time >= exc.requester_due_at
        ]
    else:
        wanted_plants = {p.upper() for p in plants} if plants is not None else None
        pick = getattr(repository, "list_due_for_escalation", None)
        if pick is not None:  # the SQL repository filters and limits in the database
            due = pick(as_of_time, plants=wanted_plants, limit=limit)
        else:
            due = sorted(
                (
                    exc
                    for exc in repository.list(status=ExceptionStatus.AWAITING_REQUESTER)
                    if exc.requester_due_at is not None
                    and as_of_time >= exc.requester_due_at
                    and (wanted_plants is None or exc.plant.upper() in wanted_plants)
                ),
                key=lambda exc: (exc.requester_due_at, exc.exception_id),
            )
            if limit is not None:
                due = due[:limit]
    # A quantity override is a record, not a question: never the HOD's to chase.
    due = [exc for exc in due if exc.exception_type is not ExceptionType.QUANTITY_OVERRIDE]
    for exception in due:
        hod_id = escalation_recipient_provider.get_hod(
            material=exception.material, plant=exception.plant, requester_id=exception.owner_requester_id
        )
        if hod_id:
            updated = _transition(
                exception,
                ExceptionStatus.ESCALATED,
                repository=repository,
                as_of_time=as_of_time,
                actor_id=None,
                actor_type="SYSTEM",
                event_type=EventType.ESCALATED_TO_HOD,
                metadata={"hod_id": hod_id},
                escalated_at=as_of_time,
                current_assignee_type=AssigneeType.HOD,
                current_assignee_id=hod_id,
                routing_status=RoutingStatus.RESOLVED,
            )
            subject = "Escalation Required – Exception Not Confirmed"
            body = _hod_message(updated, as_of_time)
            for channel in (NotificationChannel.PLATFORM_QUEUE, NotificationChannel.EMAIL):
                _notify(repository, notification_port, updated, channel, hod_id, subject=subject, body=body, as_of_time=as_of_time, event_type=EXCEPTION_ESCALATED)
            escalated += 1
        else:
            _transition(
                exception,
                ExceptionStatus.ESCALATED,
                repository=repository,
                as_of_time=as_of_time,
                actor_id=None,
                actor_type="SYSTEM",
                event_type=EventType.ROUTING_FAILED,
                metadata={"detail": "no HOD could be resolved for this material/plant"},
                escalated_at=as_of_time,
                current_assignee_type=None,
                current_assignee_id=None,
                routing_status=RoutingStatus.PENDING,
            )
            routing_pending += 1
    return EscalationRunResult(as_of_time=as_of_time, escalated=escalated, routing_pending=routing_pending)


def submit_confirmation(
    *,
    exception_id: str,
    reason_category: str,
    free_text: str,
    actor_id: str,
    as_of_time: datetime,
    repository: ExceptionRepository,
) -> ActException:
    """Requester confirmation + structured justification. Only valid from
    ``AWAITING_REQUESTER`` -- ``state_machine.validate_transition`` (via
    ``_transition``) rejects anything else, including an exception that was
    never routed (``OPEN``) or already resolved."""
    exception = repository.get(exception_id)
    if exception is None:
        raise LookupError(f"no ACT exception {exception_id!r}")

    confirmation = RequesterConfirmation(
        exception_id=exception_id,
        reason_category=reason_category,
        free_text=free_text,
        actor_id=actor_id,
        submitted_at=as_of_time,
    )
    updated = _transition(
        exception,
        ExceptionStatus.CONFIRMED,
        repository=repository,
        as_of_time=as_of_time,
        actor_id=actor_id,
        actor_type="REQUESTER",
        event_type=EventType.REQUESTER_CONFIRMED,
        metadata={"reason_category": reason_category},
    )
    # The confirmation itself, and its JUSTIFICATION_ADDED audit event, are
    # only persisted once the transition above has validated and succeeded --
    # an invalid transition raises before either is written.
    repository.save_confirmation(confirmation)
    repository.append_event(
        ExceptionEvent(
            exception_id=exception_id,
            event_type=EventType.JUSTIFICATION_ADDED,
            from_status=exception.status,
            to_status=updated.status,
            actor_id=actor_id,
            actor_type="REQUESTER",
            timestamp=as_of_time,
            metadata={"reason_category": reason_category},
        )
    )
    return updated


def get_cross_plant_stock(exception: ActException, provider: CrossPlantStockProvider) -> list[CrossPlantStockInfo]:
    """Informational-only cross-plant stock context for one exception. Never
    used to create a reservation or transfer at another plant -- see this
    module's docstring."""
    return provider.get_other_plant_stock(material=exception.material, exclude_plant=exception.plant)
