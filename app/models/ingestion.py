"""Record of every extract file loaded into the database.

The seed script loads ~28 SAP extract workbooks, several of them split across
two files by Excel's row ceiling. Without a record of what was loaded, "is this
database current, and from which extract?" has no answer, and a partial or
repeated load is invisible.

This is foundation-level, not initiative-level: I07, I08 and I13 all read tables
this fills, so all three need to know when they were last filled.
"""

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class IngestionRun(Base):
    """One load of one source file into one target table."""

    __tablename__ = "ingestion_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # The extract file, as delivered -- e.g. "MSEG_1.XLSX". Not a path: paths
    # differ per machine, and the file name is what the SAP team refers to.
    source_file: Mapped[str] = mapped_column(String(255), index=True)

    # The table the rows landed in.
    target_table: Mapped[str] = mapped_column(String(128), index=True)

    row_count: Mapped[int] = mapped_column(Integer)

    # Content hash of the source file, so a re-run can tell "same file again"
    # from "the SAP team sent a new extract under the same name".
    source_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)

    status: Mapped[str] = mapped_column(String(32))

    # Populated when status is a failure. Text, not String: tracebacks are long.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return (
            f"<IngestionRun {self.source_file} -> {self.target_table} "
            f"rows={self.row_count} status={self.status}>"
        )


class ODataRefreshCompletion(Base):
    """One SET the nightly OData refresh (``app.ingest.refresh``) read and merged successfully -- written whether or not
    any row changed.

    Why a table of its own and not an ``ingestion_run`` row: ``ingestion_run`` is written only when a merge changed
    something, and the I08 register and the I13 snapshot watch it to decide whether to rebuild. A row there on every
    refresh would rebuild them every night. Nothing watches this table for rebuilds.

    I07's SAP adoption check reads it to know that MARC (``MaterialPlantSet``, read whole) was re-read after a tracking
    window closed before it calls anything Not adopted.
    """

    __tablename__ = "odata_refresh_completion"
    __table_args__ = (Index("ix_odata_refresh_completion_set", "entity_set", "completed_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_set: Mapped[str] = mapped_column(String(64))
    """The OData set, e.g. ``MaterialPlantSet``."""
    scope: Mapped[str] = mapped_column(String(64))
    """``whole`` or the window read, e.g. ``last 12m (from 2025-12-02)``."""
    rows: Mapped[int] = mapped_column(Integer)
    """Rows SAP returned for the read (not rows changed)."""
    detail: Mapped[str | None] = mapped_column(String(255), nullable=True)
    """What the load said, e.g. the merge summary; for a person reading the audit."""
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def __repr__(self) -> str:
        return f"<ODataRefreshCompletion {self.entity_set} {self.scope} at {self.completed_at}>"
