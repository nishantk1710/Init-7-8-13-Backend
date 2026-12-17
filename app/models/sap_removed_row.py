"""Rows of a raw_<table> that SAP no longer returns: tracked, confirmed, archived.

The merge every SAP read goes through updates and inserts; it never deletes.
A row removed outright in SAP -- no deletion flag, no change document, just
gone (16 purchase requisition items on PRD, 30 Nov 2026) -- therefore stays in
``raw_<table>`` for ever, and the pages keep showing it as open.

The open-documents re-read (``app.ingest.open_docs``) asks SAP for every open
document by key several times a day and sees which of our rows did not come
back. ``app.ingest.sap_removed`` keeps one row here per such raw row:

``missing``
    SAP did not return it; ``miss_count`` clean reads so far, since
    ``first_missing_at``. Nothing has been changed in raw_<table>.
``held``
    Confirmed missing, but a guard kept it (``note`` says which: closed or old
    on our side, named by an I8 attestation, the safety brake, the
    verification read). Still counted on every read; re-checked every run.
``deleted``
    Confirmed, verified by a fresh read of its document, then copied whole into
    ``row_json`` and deleted from raw_<table> in the same transaction.
``returned``
    SAP returned it again (or it is back in raw_<table>) -- nothing to do.
``kept``
    Put back by hand (``python -m app.ingest --sap-removed-restore ID``). Never
    deleted again by the job, whatever SAP says.
``flagged``
    A row of a small set read whole (the DOA and request approval matrices,
    SAP users, departments, release-code names): missing from
    ``SAP_REMOVED_MIN_MISSES`` complete whole reads in a row. It stays in
    raw_<table> -- these sets are never deleted from. A reader that picks an
    owner, an approver or a department leaves it out (the ``in_sap`` column of
    its ``n_<table>`` view is 0); a name looked up for an old document still
    finds it. Back to ``returned`` as soon as SAP returns it.

Backend only: no page reads this table directly.
"""

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

STATUS_MISSING = "missing"
STATUS_HELD = "held"
STATUS_DELETED = "deleted"
STATUS_RETURNED = "returned"
STATUS_KEPT = "kept"
STATUS_FLAGGED = "flagged"


class SapRemovedRow(Base):
    """One raw row SAP stopped returning, and what was done about it."""

    __tablename__ = "sap_removed_row"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # The OData set it was read through, and the table it sits in.
    entity_set: Mapped[str] = mapped_column(String(64))
    raw_table: Mapped[str] = mapped_column(String(128))

    # The row's identity key, compared the way the views compare keys (leading
    # zeros dropped), joined by '/': '1000326785/10'. With ``raw_table``, unique.
    # (Not called 'identity': that is a reserved word in T-SQL.)
    row_key: Mapped[str] = mapped_column(String(200))

    # The document it belongs to ('1000326785'), as SAP spells it: what the
    # verification read asks SAP for.
    document_key: Mapped[str] = mapped_column(String(64))

    # The identity columns as stored, JSON ({"BANFN": "1000326785", "BNFPO": "00010"}).
    key_values: Mapped[str] = mapped_column(Text)

    status: Mapped[str] = mapped_column(String(16))
    miss_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    first_missing_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_missing_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # The deleted raw row(s), whole, JSON: a list of {column: value}. Normally
    # one; two when the table held the same row under two key spellings.
    row_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Why it is held, or what the verification read found. Overwritten each run.
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)

    __table_args__ = (
        UniqueConstraint("raw_table", "row_key", name="uq_sap_removed_row_table_key"),
        Index("ix_sap_removed_row_status", "raw_table", "status"),
    )

    def __repr__(self) -> str:
        return f"<SapRemovedRow {self.id} {self.raw_table} {self.row_key} {self.status}>"
