"""``i8_register_import``: another environment's Repair Register, served here.

The Repair Register on non-prod shows **prod's** lines (15 Dec 2026): a
snapshot built by THIS code against prod's data is exported read-only
(``python -m app.initiatives.i8.register_import export``), loaded into these
tables (``... load``), and served back through the same routes when the page
asks for it (``?source=prod``). Every other screen keeps this environment's
own data.

Why the snapshot, and not one row per register line
---------------------------------------------------
I13's Reservations tab stores one row per ledger row and filters them in SQL
(``app/models/i13_reservations_import.py``). The register cannot be done that
way. It has twenty query filters, summary cards and an Excel export, and every
one of them runs in memory over the ``Snapshot`` object rather than in SQL.
Storing the rows would mean writing all twenty filters a second time against a
different shape, and keeping the two in step for ever -- and the first time
they disagreed, the page and its own Excel download would differ.

Storing the snapshot instead means the imported data is filtered, paged,
summarised and exported by the code that already does it. There is no second
implementation to drift.

The payload is the encoding ``i8_snapshot_run`` already uses
(``app/initiatives/i8/snapshot_store/codec.py``), so ``codec_version`` decides
whether a payload may be served: it is recorded on the way in and checked on
the way out. A payload from code of another shape is refused rather than
half-decoded -- the same rule the stored snapshot lives by.

* ``i8_register_import_run`` -- one row per load: where the rows came from, as
  of when, and whether the load finished. The newest ``ready`` run is the one
  served; an older run's rows are deleted once a newer one is ready, so a load
  never shows half a register.
* ``i8_register_import_verdict`` -- the assistant verdicts behind the Session /
  Verdict column, keyed as the register looks them up
  (``requisition`` + ``requisition_item``). They are held here rather than in
  ``i8_assistant_verdict`` for the same reason as everything else: that table
  is this environment's own, and an import must not write to it.

No SAP table is copied and this environment's ``i8_snapshot_run`` is left
alone. The fingerprint watcher goes on rebuilding non-prod's own snapshot, and
the register still serves it for every request that does not ask for an import.

To take it away: ``I8_REGISTER_IMPORT_ENABLED`` off (instant),
``... register_import clear`` (the data), or the migration's downgrade (the
tables).
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class RegisterImportRun(Base):
    """One load. The newest ``ready`` row is the register an import serves."""

    __tablename__ = "i8_register_import_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    #: ``loading`` while the payload and its verdicts go in, ``ready`` once
    #: they both have. Nothing is served from a ``loading`` run: a reader that
    #: took one would show a register with no verdicts on it.
    status: Mapped[str] = mapped_column(String(16), index=True)

    #: The environment the rows came from, as the page names it (``prod``).
    #: The page asks for a source by this name, so it is matched, not assumed.
    source: Mapped[str] = mapped_column(String(16), index=True)

    #: When the export read the source database, and what it read.
    exported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    #: The source snapshot's own reference date -- the "as at" the register
    #: counts days open and overdue from. Shown to the viewer, so a borrowed
    #: register cannot be mistaken for today's.
    reference_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    snapshot_built_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The source's ``i8_snapshot_run.version``, for tracing a register back to
    #: the build it came from.
    snapshot_version: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: Checked before the payload is decoded. See the module docstring.
    codec_version: Mapped[int] = mapped_column(Integer)
    payload: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    payload_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: What was in it, for ``status`` to print without decoding the payload.
    lines: Mapped[int] = mapped_column(Integer, default=0)
    verdicts: Mapped[int] = mapped_column(Integer, default=0)

    #: The file it was loaded from, so a run can be traced to an artefact.
    source_file: Mapped[str | None] = mapped_column(String(260), nullable=True)
    loaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class RegisterImportVerdict(Base):
    """One stored verdict, as the register looks it up.

    ``payload`` is the whole ``i8_assistant_verdict`` row as JSON, not a column
    per field. The register reads a verdict through thirty-odd attributes and
    the rules behind them change often; mirroring the columns here would mean
    this table needed a migration every time that one did, for a copy that is
    thrown away when the import is cleared. JSON keeps the shape in one place.
    Decimals travel as strings -- these are money and quantities, and a float
    round trip is how 1234.56 becomes 1234.5599999.
    """

    __tablename__ = "i8_register_import_verdict"
    __table_args__ = (
        Index("ix_i8_register_import_verdict_key", "run_id", "requisition", "requisition_item"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("i8_register_import_run.id", ondelete="CASCADE"), index=True
    )
    #: The register's own key. A row whose PR has no item is not exported at
    #: all: it could never be matched, and carrying it would only invite a
    #: lookup that matched the wrong line.
    requisition: Mapped[str] = mapped_column(String(10))
    requisition_item: Mapped[str] = mapped_column(String(5))
    payload: Mapped[str] = mapped_column(Text)
