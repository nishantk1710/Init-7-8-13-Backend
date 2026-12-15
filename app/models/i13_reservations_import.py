"""``i13_reservations_import``: another environment's Reservations tab, served here.

The Ledger's Reservations tab on non-prod shows **prod's** reservations
(15 Dec 2026): prod's own ``/utilisation-ledger`` rows are exported read-only
(``python -m app.initiatives.i13.reservations_import export``), loaded into
this table (``... load``) with each row's verdict and saving worked out on
load, and served back through the same route in the same shape when the tab
asks for them (``?source=prod``). Every other screen keeps this environment's
own data.

* ``i13_reservations_import_run`` -- one row per load: where the rows came
  from, as of when, and whether the load finished. The newest ``ready`` run is
  the one served; an older run's rows are deleted once a newer one is ready,
  so a load never shows half a table.
* ``i13_reservations_import`` -- one row per ledger row, in the exporting
  route's own order (``seq``), with the columns the tab filters on and the
  route's row as JSON (``payload``), plus the verdict and saving
  (``assessment``, JSON).

No SAP table is copied. To take it away: ``I13_RESERVATIONS_IMPORT_ENABLED``
off (instant), ``... reservations_import clear`` (the data), or the
migration's downgrade (the tables).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ReservationsImportRun(Base):
    __tablename__ = "i13_reservations_import_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: ``loading`` while rows go in, ``ready`` once they all have.
    status: Mapped[str] = mapped_column(String(16), index=True)
    #: The environment the rows came from, as the tab names it (``prod``).
    source: Mapped[str] = mapped_column(String(16))
    #: When the export read them, and the snapshot version and SAP date it read.
    exported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    snapshot_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sap_as_of: Mapped[date | None] = mapped_column(Date, nullable=True)
    snapshot_built_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ledger_file: Mapped[str] = mapped_column(String(200))
    #: The "AI on the day" sizing file the Non-AI verdicts came from, and the
    #: created dates it covers.
    sizing_file: Mapped[str | None] = mapped_column(String(200), nullable=True)
    sized_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    sized_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: Material series / numbers left out of the verdict, as given to the loader.
    excluded: Mapped[str] = mapped_column(String(200), default="")
    rows: Mapped[int] = mapped_column(Integer, default=0)
    loaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReservationsImportRow(Base):
    __tablename__ = "i13_reservations_import"
    __table_args__ = (
        Index("ix_i13_reservations_import_run_seq", "run_id", "seq"),
        Index("ix_i13_reservations_import_run_number", "run_id", "reservation_number"),
        Index("ix_i13_reservations_import_run_material", "run_id", "material"),
        Index("ix_i13_reservations_import_run_class", "run_id", "verdict_class"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("i13_reservations_import_run.id", ondelete="CASCADE"))
    #: The exporting route's order: newest created first, then newest number.
    seq: Mapped[int] = mapped_column(Integer)
    reservation_number: Mapped[str] = mapped_column(String(20))
    reservation_item: Mapped[str] = mapped_column(String(10))
    material: Mapped[str] = mapped_column(String(40))
    plant: Mapped[str] = mapped_column(String(10), index=True)
    pr_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    lifecycle_status: Mapped[str] = mapped_column(String(32))
    #: RESB-CRDAT.
    created_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: Made through the assistant: its item text names a session.
    is_ai: Mapped[bool] = mapped_column(Boolean)
    session_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: disagree / covered / justified / same-higher / guide / not-enough /
    #: not-judged (Non-AI); ai-saved / ai-no-saving / ai-no-record (assistant).
    verdict_class: Mapped[str] = mapped_column(String(16))
    #: The first row of its reservation item: a split PO line repeats the
    #: item, and its saving must count once.
    first_of_item: Mapped[bool] = mapped_column(Boolean)
    saving_units: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    saving_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    #: The route's row as the export read it (JSON).
    payload: Mapped[str] = mapped_column(Text)
    #: The verdict, saving, reason and working (JSON; see ``assess``).
    assessment: Mapped[str] = mapped_column(Text)
