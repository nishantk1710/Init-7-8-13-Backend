"""Following a request through SAP's HOD approval: reservation request (RR10...) -> reservation.

Approvals happen in SAP and only there. After submitting a request here, the requester
raises a reservation request in SAP (ZMM_RESREQ) with our bare request ID in its header
text. SAP runs a value-based HOD chain on every item (ZMM_RESREQ_ITM: ``APPR1..4STAT``
'A' approved, 'R' rejected, blank otherwise) and creates the reservation (``RSNUM``)
once the last level approves. From then on the existing RESB.SGTXT linking
(``app.initiatives.i13.session_link``) takes over. This module reads that chain back and
never writes to SAP.

The rule (measured on QA, 11 Dec 2026, items since 2024)
--------------------------------------------------------
* **Per line, by ITEMVAL**: up to R 50,000 needs HOD 1; up to R 200,000 HOD 1 + 2;
  above, HOD 1 + 2 + 3 (``ASSISTANT_RR_BANDS``). Request totals do not separate the
  levels; line values do.
* An unneeded level is blank, like a pending one -- only the bands tell them apart.
* **SAP's record wins over the bands**: about 2% of lines were approved at more or
  fewer levels than their value says. A status at a level beyond the band raises
  the levels needed; a reservation already made means nothing more was needed.
* Levels are occasionally skipped (level 2 set, level 1 blank): a blank level
  below one that has a status is *skipped*, not pending.
* Level 4 has had no approval since 2025 and is never asked for by the bands; it
  is shown if SAP fills it in. Level B is always blank and is not read.

Linking
-------
The RR header text names the request (:func:`request_refs_in`, checksum-checked, so
an ID that happens to start with "RR" is no problem); each RR item is tied to the
request's line for the same material and plant, as reservations are.

The sync keeps ``reservation_request_link`` in step: one row per RR item that maps
to a line, rewritten as SAP moves on. Screens read only that table.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import bindparam, delete, exists, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.reservation_request_link import ReservationRequestLink

logger = logging.getLogger(__name__)

# --- statuses ------------------------------------------------------------------------

#: A line's status. NOT_RAISED is never stored: it is a line with no row.
PENDING = "PENDING"
REJECTED = "REJECTED"
APPROVED = "APPROVED"
"""Every level needed has approved; SAP has not made the reservation yet (it makes one
per RR, so a line can wait here for the RR's other lines)."""
RESERVED = "RESERVED"
CANCELLED = "CANCELLED"
NOT_RAISED = "NOT_RAISED"
STATUSES = (NOT_RAISED, PENDING, REJECTED, APPROVED, RESERVED, CANCELLED)

#: One level's state.
LEVEL_APPROVED = "approved"
LEVEL_REJECTED = "rejected"
LEVEL_PENDING = "pending"
"""The level SAP is waiting on now."""
LEVEL_WAITING = "waiting"
"""Needed, after the pending one."""
LEVEL_SKIPPED = "skipped"
LEVEL_NOT_REQUIRED = "not_required"

LEVELS = (1, 2, 3, 4)
DEFAULT_BANDS = "50000:1,200000:2,*:3"

#: SQL Server takes at most 2,100 parameters in one statement.
_CHUNK = 500


# --- the bands -------------------------------------------------------------------------


@dataclass(frozen=True)
class Bands:
    limits: tuple[tuple[Decimal, int], ...]
    """(upper limit, levels), ascending. A value up to and including the limit."""
    above: int

    def levels_for(self, value: Decimal | None) -> int:
        """Levels a line of this value needs. An unknown value needs one -- SAP's
        record raises it when more were asked for."""
        if value is None:
            return 1
        for limit, levels in self.limits:
            if value <= limit:
                return levels
        return self.above


def parse_bands(raw: str) -> Bands:
    """``"50000:1,200000:2,*:3"`` -> :class:`Bands`. Raises ``ValueError`` on anything else."""
    limits: list[tuple[Decimal, int]] = []
    above: int | None = None
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        limit_text, sep, levels_text = part.partition(":")
        if not sep:
            raise ValueError(f"{part!r} is not limit:levels")
        levels = int(levels_text.strip())
        if levels not in LEVELS:
            raise ValueError(f"{part!r}: levels must be 1 to 4")
        if limit_text.strip() == "*":
            above = levels
            continue
        try:
            limit = Decimal(limit_text.strip())
        except InvalidOperation:
            raise ValueError(f"{part!r}: {limit_text!r} is not a number") from None
        if limits and (limit <= limits[-1][0] or levels < limits[-1][1]):
            raise ValueError(f"{part!r}: limits must rise, and levels must not fall")
        limits.append((limit, levels))
    if not limits and above is None:
        raise ValueError("no bands")
    if above is None:
        above = limits[-1][1]
    if limits and above < limits[-1][1]:
        raise ValueError("the '*' band must need at least as many levels as the last limit")
    return Bands(tuple(limits), above)


def bands(settings=None) -> Bands:
    settings = settings or get_settings()
    try:
        return parse_bands(settings.assistant_rr_bands)
    except ValueError as error:
        logger.error("ASSISTANT_RR_BANDS %r is not valid (%s); using %s", settings.assistant_rr_bands, error, DEFAULT_BANDS)
        return parse_bands(DEFAULT_BANDS)


# --- one line --------------------------------------------------------------------------


@dataclass(frozen=True)
class LevelRecord:
    """One level as SAP holds it on the item."""

    status: str | None
    by: str | None = None
    on: date | None = None


@dataclass(frozen=True)
class LineStatus:
    status: str
    current_level: int | None
    """The level pending (PENDING) or that rejected (REJECTED)."""
    levels_needed: int
    pending_since: date | None
    states: tuple[str, ...]
    """Per level 1-4: approved, rejected, pending, waiting, skipped or not_required."""


def _mark(status: str | None) -> str | None:
    value = (status or "").strip().upper()
    return value if value in ("A", "R") else None


def line_status(
    levels: Sequence[LevelRecord],
    *,
    value: Decimal | None,
    bands: Bands,
    deleted: bool = False,
    reservation: str | None = None,
    created_on: date | None = None,
) -> LineStatus:
    """Where one RR item stands. ``levels`` are levels 1-4 in order."""
    levels = list(levels) + [LevelRecord(None)] * (len(LEVELS) - len(levels))
    marks = [_mark(level.status) for level in levels[: len(LEVELS)]]
    top = max((n for n, mark in enumerate(marks, 1) if mark), default=0)
    needed = max(bands.levels_for(value), top)
    rejected_at = next((n for n, mark in enumerate(marks, 1) if mark == "R"), None)

    states: list[str] = []
    for n, mark in enumerate(marks, 1):
        if mark == "A":
            states.append(LEVEL_APPROVED)
        elif mark == "R":
            states.append(LEVEL_REJECTED)
        elif n < top:
            states.append(LEVEL_SKIPPED)
        elif n <= needed:
            states.append(LEVEL_WAITING)
        else:
            states.append(LEVEL_NOT_REQUIRED)

    reserved = bool((reservation or "").strip())
    if deleted or reserved or rejected_at is not None:
        # Nothing more will happen on this item: what was still to come is not required.
        states = [LEVEL_NOT_REQUIRED if s == LEVEL_WAITING else s for s in states]
        if deleted:
            return LineStatus(CANCELLED, None, needed, None, tuple(states))
        if reserved:
            # SAP made the reservation: the levels it took were the levels needed.
            return LineStatus(RESERVED, None, max(top, 1), None, tuple(states))
        return LineStatus(REJECTED, rejected_at, needed, None, tuple(states))

    pending = next((n for n, s in enumerate(states, 1) if s == LEVEL_WAITING), None)
    if pending is None:
        return LineStatus(APPROVED, None, needed, None, tuple(states))
    states[pending - 1] = LEVEL_PENDING
    since = max(
        (levels[n - 1].on for n in range(1, pending) if marks[n - 1] == "A" and levels[n - 1].on),
        default=None,
    )
    return LineStatus(PENDING, pending, needed, since or created_on, tuple(states))


def levels_of(row: ReservationRequestLink) -> list[LevelRecord]:
    return [
        LevelRecord(getattr(row, f"level{n}_status"), getattr(row, f"level{n}_by"), getattr(row, f"level{n}_on"))
        for n in LEVELS
    ]


def status_of(row: ReservationRequestLink, bands_: Bands) -> LineStatus:
    """A stored row's status, worked out again (the per-level states are not stored)."""
    return line_status(
        levels_of(row),
        value=row.item_value,
        bands=bands_,
        deleted=row.deleted,
        reservation=row.reservation_number,
        created_on=row.rr_created_on,
    )


def request_status(line_statuses: Iterable[str]) -> str:
    """One status for a request, from its lines' current rows: the one that most needs
    attention. A request with none is NOT_RAISED; cancelled lines count only when
    every line is."""
    found = set(line_statuses)
    if not found:
        return NOT_RAISED
    live = found - {CANCELLED}
    if not live:
        return CANCELLED
    for status in (REJECTED, PENDING, APPROVED):
        if status in live:
            return status
    return RESERVED


# --- reading SAP (the n_ views) --------------------------------------------------------

_HEADERS_SQL = text(
    "SELECT request, text, department_code, created_on, created_by "
    "FROM n_zmm_resreq WHERE created_on >= :since AND text IS NOT NULL AND text <> ''"
)
_ITEM_COLUMNS = ", ".join(
    ["request", "request_item", "material", "plant", "item_value", "deleted", "reservation"]
    + [f"approval_{n}_{part}" for n in LEVELS for part in ("status", "by", "on")]
)
_ITEMS_SQL = text(f"SELECT {_ITEM_COLUMNS} FROM n_zmm_resreq_itm WHERE request IN :requests").bindparams(
    bindparam("requests", expanding=True)
)


def _text(value: Any, length: int | None = None) -> str | None:
    found = ("" if value is None else str(value)).strip()
    if not found:
        return None
    return found[:length] if length else found


def _date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _decimal(value: Any) -> Decimal | None:
    """ITEMVAL comes through the view as text ("65794.000"): a Decimal, never a float."""
    if value is None:
        return None
    try:
        return Decimal(str(value).strip())
    except InvalidOperation:
        return None


def material_key(value: Any) -> str:
    """How the views key a material: trimmed, leading zeros stripped -- applied to both sides."""
    return (_text(value) or "").upper().lstrip("0")


@dataclass(frozen=True)
class _Header:
    rr_number: str
    text: str
    department_code: str | None
    created_on: date | None
    created_by: str | None


def _read_headers(db: Session, since: date) -> list[_Header]:
    rows = db.execute(_HEADERS_SQL, {"since": since.isoformat()}).all()
    found = []
    for row in rows:
        number = _text(row.request)
        if number:
            found.append(
                _Header(number, row.text or "", _text(row.department_code, 16), _date(row.created_on), _text(row.created_by, 16))
            )
    return found


def _read_items(db: Session, rr_numbers: Sequence[str]) -> list[Any]:
    items: list[Any] = []
    numbers = sorted(set(rr_numbers))
    for start in range(0, len(numbers), _CHUNK):
        items.extend(db.execute(_ITEMS_SQL, {"requests": numbers[start : start + _CHUNK]}).all())
    return items


# --- the sync --------------------------------------------------------------------------


@dataclass
class SyncResult:
    requests: int = 0
    """Requests followed."""
    sap_requests: int = 0
    """RRs naming one of them."""
    items: int = 0
    """RR items tied to a line."""
    added: int = 0
    changed: int = 0
    removed: int = 0
    unmatched: int = 0
    """RR items whose material is not on the request."""
    note: str | None = None
    rr_numbers: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if self.note:
            return self.note
        return (
            f"{self.requests} request(s) followed, {self.sap_requests} SAP reservation request(s), "
            f"{self.items} item(s) ({self.added} new, {self.changed} changed, {self.removed} removed, "
            f"{self.unmatched} not on the request)"
        )


def _requests_in_scope(db: Session, request_ids: Iterable[str] | None, now: datetime, settings) -> dict[str, datetime]:
    from app.assistant.models import AssistantRequest

    stmt = select(AssistantRequest.id, AssistantRequest.issued_at)
    if request_ids is not None:
        wanted = sorted(set(request_ids))
        if not wanted:
            return {}
        stmt = stmt.where(AssistantRequest.id.in_(wanted))
    else:
        stmt = stmt.where(AssistantRequest.issued_at >= now - timedelta(days=max(settings.assistant_rr_sync_lookback_days, 1)))
    return {request_id: issued_at for request_id, issued_at in db.execute(stmt).all()}


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def sync(
    db: Session,
    *,
    request_ids: Iterable[str] | None = None,
    now: datetime | None = None,
    settings=None,
) -> SyncResult:
    """Bring ``reservation_request_link`` in step with SAP for these requests (default:
    every request issued in the last ``ASSISTANT_RR_SYNC_LOOKBACK_DAYS``). The caller
    commits. Never raises for an unreadable view (a system before the December
    transport): it says so in the result and writes nothing."""
    from app.initiatives.i13.session_link import load_request_lines, request_refs_in

    settings = settings or get_settings()
    now = _aware(now or datetime.now(timezone.utc))
    if not settings.assistant_rr_approval_enabled:
        return SyncResult(note="off (ASSISTANT_RR_APPROVAL_ENABLED is false)")

    scope = _requests_in_scope(db, request_ids, now, settings)
    if not scope:
        return SyncResult(note="no request to follow")
    # An RR cannot name a request before the request existed. A day back for clocks.
    since = min(_aware(issued) for issued in scope.values()).date() - timedelta(days=1)

    try:
        headers = _read_headers(db, since)
        request_of: dict[str, str] = {}
        header_of: dict[str, _Header] = {}
        for header in headers:
            for ref in request_refs_in(header.text).valid:
                if ref.request_id in scope:
                    # One RR names one request; should it name two, the first one read keeps it.
                    request_of.setdefault(header.rr_number, ref.request_id)
                    header_of[header.rr_number] = header
                    break
        items = _read_items(db, list(request_of)) if request_of else []
    except DBAPIError as error:
        db.rollback()
        logger.info("RR approvals: the reservation request views are not readable (%s)", error.__class__.__name__)
        return SyncResult(requests=len(scope), note="SAP reservation request views not readable; nothing changed")

    lines = load_request_lines(db, scope)
    line_by_key = {
        (request_id, material_key(line.material), (line.plant or "").strip()): line
        for request_id, request_lines in lines.items()
        for line in request_lines
    }
    bands_ = bands(settings)
    result = SyncResult(requests=len(scope), sap_requests=len(request_of), rr_numbers=sorted(request_of))

    wanted: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        rr_number = _text(item.request)
        rr_item = _text(item.request_item)
        if not rr_number or not rr_item or rr_number not in request_of:
            continue
        request_id = request_of[rr_number]
        line = line_by_key.get((request_id, material_key(item.material), (_text(item.plant) or "")))
        if line is None:
            result.unmatched += 1
            continue
        header = header_of[rr_number]
        levels = [
            LevelRecord(
                _mark(getattr(item, f"approval_{n}_status")),
                _text(getattr(item, f"approval_{n}_by"), 16),
                _date(getattr(item, f"approval_{n}_on")),
            )
            for n in LEVELS
        ]
        value = _decimal(item.item_value)
        deleted = bool(_text(item.deleted))
        reservation = _text(item.reservation, 20)
        status = line_status(
            levels, value=value, bands=bands_, deleted=deleted, reservation=reservation, created_on=header.created_on
        )
        values: dict[str, Any] = {
            "request_id": request_id,
            "session_id": line.session_id,
            "line_no": line.line_no,
            "material": (_text(item.material) or "")[:40],
            "plant": (_text(item.plant) or "")[:10],
            "department_code": header.department_code,
            "item_value": value,
            "rr_created_on": header.created_on,
            "rr_created_by": header.created_by,
            "deleted": deleted,
            "reservation_number": reservation,
            "status": status.status,
            "current_level": status.current_level,
            "levels_needed": status.levels_needed,
            "pending_since": status.pending_since,
        }
        for n, level in zip(LEVELS, levels):
            values[f"level{n}_status"] = level.status
            values[f"level{n}_by"] = level.by
            values[f"level{n}_on"] = level.on
        wanted[(rr_number, rr_item[:10])] = values
    result.items = len(wanted)

    existing_filter = [ReservationRequestLink.request_id.in_(list(scope))]
    if request_of:
        existing_filter.append(ReservationRequestLink.rr_number.in_(list(request_of)))
    existing = {
        (row.rr_number, row.rr_item): row
        for row in db.execute(select(ReservationRequestLink).where(or_(*existing_filter))).scalars()
    }

    stale = [row.id for key, row in existing.items() if key not in wanted]
    if stale:
        db.execute(delete(ReservationRequestLink).where(ReservationRequestLink.id.in_(stale)))
        result.removed = len(stale)

    rows: list[ReservationRequestLink] = []
    for (rr_number, rr_item), values in wanted.items():
        row = existing.get((rr_number, rr_item))
        if row is None:
            row = ReservationRequestLink(
                rr_number=rr_number, rr_item=rr_item, status_changed_at=now, checked_at=now, is_current=True, **values
            )
            db.add(row)
            result.added += 1
        else:
            moved = (row.status, row.current_level) != (values["status"], values["current_level"])
            for name, value in values.items():
                setattr(row, name, value)
            if moved:
                row.status_changed_at = now
                result.changed += 1
            row.checked_at = now
        rows.append(row)

    # A line raised more than once: the newest RR item that is not deleted is its current one.
    newest: dict[str, ReservationRequestLink] = {}
    for row in rows:
        best = newest.get(row.session_id)
        if best is None or (not row.deleted, row.rr_number, row.rr_item) > (not best.deleted, best.rr_number, best.rr_item):
            newest[row.session_id] = row
    for row in rows:
        row.is_current = newest[row.session_id] is row

    db.flush()
    return result


# --- reading back (the screens) --------------------------------------------------------


def links_for_sessions(db: Session, session_ids: Sequence[str]) -> dict[str, list[ReservationRequestLink]]:
    """session id -> its rows, current first, then newest. One query."""
    found: dict[str, list[ReservationRequestLink]] = {}
    if not session_ids:
        return found
    for start in range(0, len(session_ids), _CHUNK):
        chunk = list(session_ids[start : start + _CHUNK])
        for row in db.execute(
            select(ReservationRequestLink).where(ReservationRequestLink.session_id.in_(chunk))
        ).scalars():
            found.setdefault(row.session_id, []).append(row)
    for rows in found.values():
        rows.sort(key=lambda r: (not r.is_current, _desc(r.rr_number), _desc(r.rr_item)))
    return found


def _desc(value: str) -> tuple[int, ...]:
    return tuple(-ord(c) for c in value)


def request_statuses(db: Session, request_ids: Sequence[str]) -> dict[str, str]:
    """request id -> :func:`request_status` over its lines' current rows. One query."""
    by_request: dict[str, list[str]] = {rid: [] for rid in request_ids}
    if not request_ids:
        return {}
    for request_id, status in db.execute(
        select(ReservationRequestLink.request_id, ReservationRequestLink.status).where(
            ReservationRequestLink.request_id.in_(list(request_ids)), ReservationRequestLink.is_current.is_(True)
        )
    ).all():
        by_request.setdefault(request_id, []).append(status)
    return {request_id: request_status(statuses) for request_id, statuses in by_request.items()}


def request_filter(status: str):
    """A WHERE clause on ``AssistantRequest`` for the list's approval filter: NOT_RAISED
    is a request no RR has named yet; any other status, a request with a line in it."""
    from app.assistant.models import AssistantRequest

    if status not in STATUSES:
        raise ValueError(f"unknown approval status {status!r}")
    named = select(ReservationRequestLink.id).where(ReservationRequestLink.request_id == AssistantRequest.id)
    if status == NOT_RAISED:
        return ~exists(named)
    return exists(
        named.where(ReservationRequestLink.is_current.is_(True), ReservationRequestLink.status == status)
    )


def run_job(settings=None, *, session_factory=None, now: datetime | None = None) -> str:
    """One sync over every request in the look-back, committed. For the scheduler."""
    settings = settings or get_settings()
    if not settings.assistant_rr_approval_enabled:
        return "disabled (ASSISTANT_RR_APPROVAL_ENABLED is false)"
    if session_factory is None:
        from app.core.db import get_sessionmaker

        session_factory = get_sessionmaker()
    with session_factory() as db:
        result = sync(db, now=now, settings=settings)
        db.commit()
    return result.summary()


__all__ = [
    "APPROVED",
    "Bands",
    "CANCELLED",
    "LevelRecord",
    "LineStatus",
    "NOT_RAISED",
    "PENDING",
    "REJECTED",
    "RESERVED",
    "STATUSES",
    "SyncResult",
    "line_status",
    "links_for_sessions",
    "parse_bands",
    "request_filter",
    "request_status",
    "request_statuses",
    "run_job",
    "status_of",
    "sync",
]
