"""SAP reservation request item <-> assistant request line, with its HOD approval chain.

A requester raises an SAP reservation request (``RR10xxxxxx``, ZMM_RESREQ) with our bare
request ID in the header text; SAP runs the value-based HOD chain on each item
(ZMM_RESREQ_ITM, ``APPR1..4STAT``) and creates the reservation (``RSNUM``) once the last
level approves. ``app.assistant.rr_approval.sync`` reads those back and keeps one row
here per RR item it could tie to a request line (request + material + plant).

Derived and mutable, like ``session_reservation_link``: a later sync rewrites a row as
SAP moves on, and removes one whose RR no longer names the request. Not in
``app.assistant.models``, whose tables are append-only. The request and session screens
read only this table, never the ``n_zmm_*`` views.

``is_current``: a line raised twice in SAP (rejected, then raised again) has a row per
RR item; the newest one that is not deleted is the line's current one, and the screens
and the list filter read that one.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, Index, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ReservationRequestLink(Base):
    __tablename__ = "reservation_request_link"
    __table_args__ = (
        UniqueConstraint("rr_number", "rr_item", name="uq_reservation_request_link_item"),
        Index("ix_reservation_request_link_request_current", "request_id", "is_current", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # --- our side -----------------------------------------------------------------
    request_id: Mapped[str] = mapped_column(String(32))
    session_id: Mapped[str] = mapped_column(String(32), index=True)
    line_no: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # --- SAP's side (ZMM_RESREQ / ZMM_RESREQ_ITM, as the n_ views give them) --------
    rr_number: Mapped[str] = mapped_column(String(20), index=True)
    rr_item: Mapped[str] = mapped_column(String(10))
    material: Mapped[str] = mapped_column(String(40))
    plant: Mapped[str] = mapped_column(String(10))
    department_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: ITEMVAL: the line's value, which decides how many HOD levels it needs.
    item_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    rr_created_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: CRNAM: the SAP user who raised the RR.
    rr_created_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: Per level: 'A' approved, 'R' rejected, null blank; the SAP user; the date.
    level1_status: Mapped[str | None] = mapped_column(String(1), nullable=True)
    level1_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    level1_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    level2_status: Mapped[str | None] = mapped_column(String(1), nullable=True)
    level2_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    level2_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    level3_status: Mapped[str | None] = mapped_column(String(1), nullable=True)
    level3_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    level3_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    level4_status: Mapped[str | None] = mapped_column(String(1), nullable=True)
    level4_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    level4_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    #: RSNUM, once the last level approved and SAP made the reservation.
    reservation_number: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # --- derived (app.assistant.rr_approval.line_status) ---------------------------
    #: PENDING, REJECTED, APPROVED (every level, no reservation yet), RESERVED, CANCELLED.
    status: Mapped[str] = mapped_column(String(16))
    #: The level waiting (PENDING) or that rejected (REJECTED); null otherwise.
    current_level: Mapped[int | None] = mapped_column(Integer, nullable=True)
    levels_needed: Mapped[int] = mapped_column(Integer)
    #: Since when the current level has been waiting: the previous approval, else the RR's creation.
    pending_since: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    #: When status or current level last changed -- what Phase 2's notices key on.
    status_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    #: The last sync that read this row from SAP.
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<ReservationRequestLink {self.rr_number}/{self.rr_item} -> {self.request_id}/{self.line_no} {self.status}>"
