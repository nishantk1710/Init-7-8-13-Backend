"""SAP HOD approval on the request and session screens: ``reservation_request_link`` as the wire shows it.

Reads only the link table (``app.assistant.rr_approval.sync`` fills it) and the cached
approval matrix -- never the ``n_zmm_*`` views. When tracking is off, or the table is not
there yet (the code deployed before its migration was run), every function answers
``None`` and the screens leave the approval block out rather than fail.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.assistant.schemas import (
    ApprovalLevelModel,
    ApproverModel,
    EarlierSapRequestModel,
    LineApprovalModel,
)
from app.assistant import rr_approval, rr_approvers
from app.core.config import get_settings
from app.models.reservation_request_link import ReservationRequestLink
from app.shared.sap_user_names import name_for

logger = logging.getLogger(__name__)


@dataclass
class Approvals:
    by_session: dict[str, LineApprovalModel] = field(default_factory=dict)
    rr_numbers: list[str] = field(default_factory=list)

    def request_status(self) -> str:
        """The request's rollup (lower-case, as on the wire)."""
        return rr_approval.request_status(a.status.upper() for a in self.by_session.values()).lower()


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _model(
    db: Session, row: ReservationRequestLink, earlier: Sequence[ReservationRequestLink], bands, settings, today: date
) -> LineApprovalModel:
    status = rr_approval.status_of(row, bands)
    pending_days = None
    approvers: list[ApproverModel] = []
    if status.status == rr_approval.PENDING:
        if status.pending_since:
            pending_days = max((today - status.pending_since).days, 0)
        approvers = [
            ApproverModel(user_id=a.user_id, name=a.name)
            for a in rr_approvers.approvers_for(
                db, department=row.department_code, level=status.current_level, plant=row.plant, today=today, settings=settings
            )
        ]
    levels = []
    for n in rr_approval.LEVELS:
        by = getattr(row, f"level{n}_by")
        levels.append(
            ApprovalLevelModel(
                level=n,
                state=status.states[n - 1],
                by=by,
                by_name=name_for(by) if by else None,
                on=getattr(row, f"level{n}_on"),
            )
        )
    return LineApprovalModel(
        status=status.status.lower(),
        rr_number=row.rr_number,
        rr_item=row.rr_item,
        item_value=None if row.item_value is None else format(row.item_value, "f"),
        department_code=row.department_code,
        rr_created_on=row.rr_created_on,
        current_level=status.current_level,
        levels_needed=status.levels_needed,
        pending_since=status.pending_since,
        pending_days=pending_days,
        overdue=pending_days is not None and pending_days >= max(settings.assistant_rr_stuck_days, 1),
        approvers=approvers,
        levels=levels,
        reservation_number=row.reservation_number,
        checked_at=row.checked_at,
        earlier=[
            EarlierSapRequestModel(rr_number=e.rr_number, rr_item=e.rr_item, status=e.status.lower()) for e in earlier
        ],
    )


def line_approvals(
    db: Session, session_ids: Sequence[str], *, settings=None, today: date | None = None
) -> Approvals | None:
    """session id -> its line's approval, for the lines an SAP reservation request names.
    ``None`` when tracking is off or the table cannot be read."""
    settings = settings or get_settings()
    if not settings.assistant_rr_approval_enabled:
        return None
    try:
        rows = rr_approval.links_for_sessions(db, list(session_ids))
    except DBAPIError as error:
        db.rollback()
        logger.warning("RR approvals not shown: reservation_request_link not readable (%s)", error.__class__.__name__)
        return None
    bands = rr_approval.bands(settings)
    today = today or _today()
    found = Approvals()
    for session_id, session_rows in rows.items():
        current, *earlier = session_rows
        found.by_session[session_id] = _model(db, current, earlier, bands, settings, today)
        for row in session_rows:
            if row.rr_number not in found.rr_numbers:
                found.rr_numbers.append(row.rr_number)
    found.rr_numbers.sort()
    return found


def request_statuses(db: Session, request_ids: Sequence[str], *, settings=None) -> dict[str, str] | None:
    """request id -> its rollup (lower-case), for the list. ``None`` when off or unreadable."""
    settings = settings or get_settings()
    if not settings.assistant_rr_approval_enabled:
        return None
    try:
        return {rid: status.lower() for rid, status in rr_approval.request_statuses(db, list(request_ids)).items()}
    except DBAPIError as error:
        db.rollback()
        logger.warning("RR approvals not shown: reservation_request_link not readable (%s)", error.__class__.__name__)
        return None
