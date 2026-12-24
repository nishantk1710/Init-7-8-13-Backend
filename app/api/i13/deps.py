"""Shared FastAPI dependencies for the Initiative 13 routes."""

import functools
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, TypeVar

from fastapi import Depends, Header, HTTPException, Query, Request, Response, status
from sqlalchemy.orm import Session

from app.core import security
from app.core.config import get_settings
from app.core.db import get_db
from app.initiatives.i13.snapshot import I13Snapshot, SnapshotBuilding, SnapshotFailed, get_i13_snapshot
from app.initiatives.i13.snapshot_store import lifecycle as store
from app.initiatives.i13.snapshot_store.reader import SqlSnapshot
from app.initiatives.i13.expected_delivery import attach_expected_delivery
from app.shared.material_facts import attach_material_facts
from app.shared.material_names import attach_material_names
from app.shared.sap_user_names import attach_sap_user_names

T = TypeVar("T")

#: Seconds a client should wait before retrying while the snapshot builds.
SNAPSHOT_RETRY_AFTER_SECONDS = 10


@dataclass(frozen=True)
class CreatedRange:
    """The Ledger tabs' created-date range (10 Dec 2026), both ends inclusive:
    RESB-CRDAT on the Reservations tab; on Procurement lines the PR's date
    (EBAN-BADAT) -- PR created at. Since 24 Dec 2026 the PO's date (EKKO-AEDAT)
    is its own range (:func:`po_created_range`), so a direct PO has no PR date."""

    start: date | None = None
    end: date | None = None

    def __bool__(self) -> bool:
        return self.start is not None or self.end is not None

    def holds(self, created_on: date | None) -> bool:
        """Whether an item created on ``created_on`` is in the range. With no
        range everything is; with one, an undated item never is."""
        if not self:
            return True
        if created_on is None:
            return False
        return (self.start is None or created_on >= self.start) and (self.end is None or created_on <= self.end)


def created_range(
    created_from: date | None = Query(None, description="Created on or after this day (YYYY-MM-DD)."),
    created_to: date | None = Query(None, description="Created on or before this day (YYYY-MM-DD)."),
) -> CreatedRange:
    """``?created_from=`` / ``?created_to=``; **422** when they are the wrong way round."""
    if created_from is not None and created_to is not None and created_from > created_to:
        raise HTTPException(status_code=422, detail="created_from is after created_to")
    return CreatedRange(created_from, created_to)


def required_range(
    required_from: date | None = Query(None, description="Required (RESB-BDTER) on or after this day (YYYY-MM-DD)."),
    required_to: date | None = Query(None, description="Required (RESB-BDTER) on or before this day (YYYY-MM-DD)."),
) -> CreatedRange:
    """``?required_from=`` / ``?required_to=``: the Reservations tab's
    requirement-date range, to follow future lines (user review, Dec 2026).
    The same inclusive range as the created one; **422** the wrong way round."""
    if required_from is not None and required_to is not None and required_from > required_to:
        raise HTTPException(status_code=422, detail="required_from is after required_to")
    return CreatedRange(required_from, required_to)


def po_created_range(
    po_created_from: date | None = Query(None, description="PO created (EKKO-AEDAT) on or after this day (YYYY-MM-DD)."),
    po_created_to: date | None = Query(None, description="PO created (EKKO-AEDAT) on or before this day (YYYY-MM-DD)."),
) -> CreatedRange:
    """``?po_created_from=`` / ``?po_created_to=``: Procurement lines' PO
    created at, kept apart from the PR's (user review, 24 Dec 2026). A line
    with no PO is never in the range; **422** the wrong way round."""
    if po_created_from is not None and po_created_to is not None and po_created_from > po_created_to:
        raise HTTPException(status_code=422, detail="po_created_from is after po_created_to")
    return CreatedRange(po_created_from, po_created_to)


#: Says, on a stored-snapshot answer to a created-date range, whether the
#: served version holds created dates: ``missing`` until the first build with
#: RECORD_LAYOUT 13, when the range matches nothing however wide it is.
CREATED_DATES_HEADER = "X-I13-Created-Dates"


def mark_created_dates(response: Response, snapshot: Any, kind: str, created: CreatedRange) -> None:
    if created and isinstance(snapshot, SqlSnapshot):
        response.headers[CREATED_DATES_HEADER] = "stored" if snapshot.has_created_dates(kind) else "missing"


def snapshot_or_live(
    live: bool = Query(
        False,
        description=(
            "Recompute from the raw tables instead of serving the I13 snapshot. "
            "For parity checks; slow on unfiltered calls."
        ),
    ),
    db: Session = Depends(get_db),
) -> I13Snapshot | SqlSnapshot | None:
    """The I13 snapshot to serve from, or ``None`` to take the live path.

    ``None`` when ``?live=true`` or when ``I13_SNAPSHOT_ENABLED`` is false.
    While the first build is still running this answers **503** with
    ``Retry-After`` -- never a slow live recompute, which would compete with
    the build for the same CPU (decision D15).
    """
    if live or not get_settings().i13_snapshot_enabled:
        return None
    return require_snapshot(db)


def require_snapshot(db: Session = Depends(get_db)) -> I13Snapshot | SqlSnapshot:
    """The snapshot, for routes that have no live path at all (GRNI, usage
    patterns). Same 503s as :func:`snapshot_or_live` while it is unavailable.

    With ``I13_SNAPSHOT_STORE=sql`` this is a :class:`SqlSnapshot` over the
    request's own session: routes check which they were given.
    """
    try:
        if store.enabled():
            return store.current(db)
        return get_i13_snapshot()
    except SnapshotBuilding as building:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "status": "building",
                "message": "I13 data is being prepared. Retry shortly.",
                "startedAt": building.started_at.isoformat() if building.started_at else None,
            },
            headers={"Retry-After": str(SNAPSHOT_RETRY_AFTER_SECONDS)},
        ) from None
    except SnapshotFailed as failed:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"status": "failed", "message": f"I13 data could not be prepared: {failed}"},
            headers={"Retry-After": str(SNAPSHOT_RETRY_AFTER_SECONDS * 6)},
        ) from None


def page(items: Sequence[T], response: Response, *, limit: int | None, offset: int = 0) -> Sequence[T]:
    """Slice ``items`` and report the unsliced total in ``X-Total-Count``.

    Bare-array bodies are kept (decision D7), so no existing caller's response
    shape changes; a caller that wants the total reads the header.
    """
    response.headers["X-Total-Count"] = str(len(items))
    if limit is None:
        return items[offset:]
    return items[offset : offset + limit]


def get_data_dir() -> Path:
    """The CSV-backed SAP/platform dataset root (see ``Settings.i13_data_dir``)."""
    return Path(get_settings().i13_data_dir)


@dataclass(frozen=True)
class Actor:
    """W6.6: who is acting on an ACT exception. See ``get_current_actor``."""

    id: str
    type: str = "USER"


def get_current_actor(
    request: Request, x_actor_id: str | None = Header(default=None, alias="X-Actor-Id")
) -> Actor:
    """Who is acting on an ACT exception, a plan or a suggestion.

    Sign-in on (``AUTH_ENABLED``): the signed-in user's Entra object ID from the
    validated token; the header is ignored. Sign-in off: the ``X-Actor-Id``
    header as before, never a request-body field. Every caller of ``Actor``
    (the W6.6 routes and application services) stays the same. See
    ``app.core.security.actor_id``.
    """
    return Actor(id=security.actor_id(request, x_actor_id))


def with_expected_delivery() -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Fill ``expected_delivery_date`` (EKET-EINDT) on a ledger route's rows
    from their PO line. Reads the in-memory list only (see
    ``app.initiatives.i13.expected_delivery``): no query on the route."""

    def decorate(route: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(route)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            result = route(*args, **kwargs)
            attach_expected_delivery(result if isinstance(result, list) else [result])
            return result

        return wrapper

    return decorate


def with_sap_user_names() -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Fill ``created_by_name`` from ``created_by`` (RESB-USNAM) on a route's
    rows: the name SAP gives that user (RESB NAME_TEXT). Reads the in-memory
    map only (see ``app.shared.sap_user_names``): no query on the route."""

    def decorate(route: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(route)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            result = route(*args, **kwargs)
            attach_sap_user_names(result if isinstance(result, list) else [result])
            return result

        return wrapper

    return decorate


def with_material_names(
    row_of: Callable[[Any], Any] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Fill ``material_description`` on whatever a list route returns, and
    ``mrp_type`` / an empty ``unit`` where the row has them.

    Placed under ``@router.get``. Reads the in-memory lists only (see
    ``app.shared.material_names`` and ``app.shared.material_facts``), so it
    adds no query to the route.
    ``row_of`` picks the object carrying ``material`` when a response row
    nests it (a confirmation and its exception).
    """

    def decorate(route: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(route)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            result = route(*args, **kwargs)
            rows = result if isinstance(result, list) else [result]
            targets = [row_of(r) for r in rows] if row_of else rows
            attach_material_names(targets)
            attach_material_facts(targets)
            return result

        return wrapper

    return decorate
