"""I07 Quarterly Deep-Dive Report -- persistence.

One table, ``i7_quarterly_report``, holding the serialized
``QuarterlyReport`` (see ``app/schemas/i7/reports.py``) so a generated report
can be listed/retrieved later without recomputing.

**Idempotency decision: unique on ``quarter`` alone, upsert-by-quarter.**
Regenerating the same quarter overwrites that quarter's single row rather
than accumulating a new one -- the report is a read-side aggregation over
current table state (see the service module's docstring), not an immutable
event; a stale, superseded snapshot sitting alongside a fresh one under the
same quarter would be a trap for a caller who lists reports and picks the
"latest" without knowing two exist. ``report_version`` therefore is NOT part
of the uniqueness constraint -- it is a plain metadata column (the schema
version of the JSON payload in ``report_json``, e.g. ``"1.0"``, taken as-is
from ``REPORT_VERSION`` in the service module), bumped only when the report
*shape* changes, never per-generation. The repository's ``save_report``
implements the overwrite with a plain get-then-update-or-insert (see
``app/initiatives/i7/reporting/repository.py``) rather than a database-level
``ON CONFLICT`` upsert, which is a Postgres-only construct the portability
rule (no ``JSONB``/``ARRAY``/``ON CONFLICT``) rules out here too.

Portable constructs only: ``report_json`` is ``Text``, not a native JSON/JSONB
column -- same reasoning as every other table in this package.
"""

from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class QuarterlyReportRecord(Base):
    """One quarter's I07 Quarterly Deep-Dive Report.

    ``status`` tracks the generation lifecycle (PENDING/RUNNING/COMPLETED/
    FAILED) so a caller can distinguish "still generating" or "last attempt
    failed" from a genuinely missing quarter -- ``report_json`` is only
    trustworthy to deserialize when ``status`` is COMPLETED; ``error`` is
    populated only on FAILED.

    The four ``*_run_id`` columns are the build-run references (feature/
    forecast/inventory/OAR) the report's figures were generated from, for
    traceability -- mirrors ``ReportMetadata``'s own fields in the schema,
    persisted alongside rather than only inside the JSON blob so a list view
    can show provenance without deserializing the payload.
    """

    __tablename__ = "i7_quarterly_report"
    __table_args__ = (
        UniqueConstraint("quarter", name="uq_i7_quarterly_report_quarter"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    quarter: Mapped[str] = mapped_column(String(16), index=True)
    """E.g. ``"Q3 2026"`` -- see ``resolve_quarter``. Unique alone: see the
    module docstring for why regeneration overwrites rather than
    accumulates."""

    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)

    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    status: Mapped[str] = mapped_column(String(32), index=True)
    """PENDING / RUNNING / COMPLETED / FAILED."""

    report_version: Mapped[str] = mapped_column(String(16))
    """The JSON payload's schema version (``QuarterlyReport``'s
    ``REPORT_VERSION``, e.g. ``"1.0"``) -- NOT part of the uniqueness
    constraint; see the module docstring."""

    report_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    """The full ``QuarterlyReport`` serialized as JSON text (``Text``, not
    JSONB, per the portability rule). ``None`` while ``status`` is PENDING/
    RUNNING/FAILED."""

    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    """Populated only when ``status`` is FAILED."""

    feature_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    forecast_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inventory_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    oar_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    materials_frozen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    """When the report's material lists were saved with it (``i7_quarterly_report_material``): set once, when the
    final report is saved. ``None`` for a report that is not final, or was finalised before the lists were kept -- its
    lists are then read live."""
    reverse_frozen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    """When the report's Stock item to OAR rows were saved with it (``i7_quarterly_report_reverse_material``). ``None``
    for a report finalised before they were kept: its Stock item to OAR sheets are then read from the stored runs."""

    def __repr__(self) -> str:
        return f"<QuarterlyReportRecord {self.quarter} status={self.status}>"


class QuarterlyReportMaterial(Base):
    """One material-plant row of a FINAL quarterly report's material lists, saved with the report.

    EVERY recommendation of the report is saved (the quarter's whole population); the report page's tables, its PDF
    and its Excel export show lists of them (all of them, the eligible OAR materials, the adopted ones). Read live, they would change after the quarter closed -- an approval
    or SAP adoption next quarter would show up in this quarter's tables. So when the final report is saved, these rows
    are saved with it, as they stood at the quarter's end, and never changed afterwards:

    * ``payload`` is the row exactly as ``GET /recommendations`` returns it (``RecommendationSummary``), with the
      status as it was at the quarter's end;
    * the flag and filter columns say which list a row is in and let the API filter and page them like the live list.
    """

    __tablename__ = "i7_quarterly_report_material"
    __table_args__ = (
        UniqueConstraint("quarter", "recommendation_row_id", name="uq_i7_quarterly_report_material_row"),
        Index("ix_i7_quarterly_report_material_quarter_generated", "quarter", "generated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    quarter: Mapped[str] = mapped_column(String(16))
    recommendation_row_id: Mapped[int] = mapped_column(Integer)
    """``i7_recommendation.id`` the row was taken from (traceability; the values are copied, not referenced)."""
    sap_material_number: Mapped[str] = mapped_column(String(40))
    sap_plant_code: Mapped[str] = mapped_column(String(8))
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    status_at_period_end: Mapped[str] = mapped_column(String(32))
    """The recommendation's status on the quarter's last day (from the approval history), not today's."""
    adopted_by_period_end: Mapped[bool] = mapped_column(Boolean)
    """SAP held the approved values (an ADOPTED adoption result) on or before the quarter's last day."""
    adopted_on: Mapped[date | None] = mapped_column(Date, nullable=True)

    in_eligible_oar: Mapped[bool] = mapped_column(Boolean)
    """In the "OAR materials that can move to Min-Max" list (OAR, conversion ELIGIBLE, with a recommended value)."""
    in_lists: Mapped[bool] = mapped_column(Boolean)
    """The report's tables list it (the Recommendations list's own exclusions applied). Every recommendation of the
    report is saved; one that the lists leave out is kept for completeness but never listed."""
    type_oar: Mapped[bool] = mapped_column(Boolean)
    type_stock_item: Mapped[bool] = mapped_column(Boolean)
    """Membership of the Recommendations list's ``type=oar`` / ``type=stock_item`` filters, as they stood."""

    search_text: Mapped[str] = mapped_column(String(400))
    """Material number and description, lower case, for the search box."""
    payload: Mapped[str] = mapped_column(Text)
    """The ``RecommendationSummary`` JSON served for the row."""


class QuarterlyReportReverseMaterial(Base):
    """One Stock item to OAR (Min-Max -> OAR) row of a FINAL quarterly report, saved with the report.

    The pipeline keeps the rows of only the newest runs (``reverse_conversion.snapshot.KEEP_RUNS``), so a quarter's run
    loses its rows soon after the quarter closes. The report's Rec / Adoption "Stock item to OAR" sheets therefore read
    these saved rows, never the run's own:

    * ``payload`` is the Excel row (column name -> value, numbers as strings), with the "Counted in Working Capital"
      cell as it was worked out when the report was saved, plus the figures the Adoption sheet needs;
    * ``convert_to_oar`` marks the rows the run put in Convert to OAR (the Adoption sheet's population).
    """

    __tablename__ = "i7_quarterly_report_reverse_material"
    __table_args__ = (
        UniqueConstraint("quarter", "sap_material_number", "sap_plant_code", name="uq_i7_quarterly_report_reverse_row"),
        Index("ix_i7_quarterly_report_reverse_quarter", "quarter", "sort_order"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    quarter: Mapped[str] = mapped_column(String(16))
    run_id: Mapped[int] = mapped_column(Integer)
    """``i7_reverse_run.id`` the rows were taken from (the run's own rows may be gone; the run record stays)."""
    sort_order: Mapped[int] = mapped_column(Integer)
    sap_material_number: Mapped[str] = mapped_column(String(40))
    sap_plant_code: Mapped[str] = mapped_column(String(8))
    convert_to_oar: Mapped[bool] = mapped_column(Boolean)
    payload: Mapped[str] = mapped_column(Text)
