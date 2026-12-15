"""A final quarterly report's Stock item to OAR rows, saved with it so the closed quarter's sheets cannot empty out.

The Min-Max -> OAR pipeline stage keeps the rows of only its newest runs (``reverse_conversion.snapshot.KEEP_RUNS``), so
the run that was in force at a quarter's end loses its rows soon after the quarter closes -- and the report's Rec / Adoption
"Stock item to OAR" sheets, read from that run, came out empty.

When a report is saved as FINAL (``repository.is_final``) the run's rows are saved with it in
``i7_quarterly_report_reverse_material``, in the same transaction, once:

* **which run**: the run in force at the quarter's end; when its rows are already gone (the report is finalised late),
  the newest run that still has rows -- :func:`pick_run` is the one rule, shared with the live (not yet final) export;
* **what is saved**: the Excel row of every material-plant of the run, with the "Counted in Working Capital" cell as it was
  worked out then, the figures the Adoption sheet needs, and whether the run put it in Convert to OAR.

A report finalised before this existed has ``reverse_frozen_at`` NULL and is read from the stored runs, as before.
Nothing ever updates or deletes a saved row.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.initiatives.i7.reporting import recommendations_export as layout
from app.models.i7_reporting import QuarterlyReportRecord, QuarterlyReportReverseMaterial

logger = get_logger(__name__)

FALLBACK_NOTE = (
    "The Min-Max to OAR run in force at this quarter's end no longer had its rows stored, so the Stock item to OAR "
    "sheets list the latest run instead (the Recommendations page's Stock item to OAR list at the time)."
)

_NUMBER_COLUMNS = frozenset(
    {layout.CURRENT_ROP, layout.CURRENT_MAX, layout.RECOMMENDED_ROP, layout.RECOMMENDED_MAX, layout.UNIT_PRICE, layout.VALUE_CHANGE}
)


def _encode(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _decode(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def pick_run(session: Session, exclusive_end):
    """``(run, report, fallback_used)``: the run in force at the quarter's end with its rows, else the newest run that
    still has rows (``fallback_used``). ``(run or None, None, False)`` when no run has rows at all."""
    from app.initiatives.i7.reverse_conversion.snapshot import latest_run, load_report_for_run, run_in_force_at

    run = run_in_force_at(session, exclusive_end)
    report = load_report_for_run(session, run)
    if report is not None and report.rows:
        return run, report, False
    latest = latest_run(session)
    if latest is not None and (run is None or latest.id != run.id):
        latest_report = load_report_for_run(session, latest)
        if latest_report is not None and latest_report.rows:
            return latest, latest_report, True
    return run, None, False


# --- freezing ------------------------------------------------------------------------------------------------


def freeze_reverse_materials(session: Session, record: QuarterlyReportRecord) -> int:
    """Save the final report's Stock item to OAR rows with it (once). Returns the rows saved; 0 when already saved.
    Runs in the caller's transaction."""
    if record.reverse_frozen_at is not None:
        return 0
    from app.api.i7.reverse_conversion_excel import counted_labels
    from app.initiatives.i7.reverse_conversion import export as reverse_export
    from app.initiatives.i7.reverse_conversion.types import ReverseCategory

    exclusive_end = record.period_end + timedelta(days=1)
    run, report, fallback = pick_run(session, exclusive_end)
    saved = 0
    if report is not None:
        counted = counted_labels(session, report.rows)
        for order, row in enumerate(report.rows):
            excel = reverse_export.excel_row(row, counted.get((row.material, row.plant), "No"))
            eligible = row.category is ReverseCategory.RECOMMENDED_FOR_OAR
            release = row.unit_price * row.minbe if eligible and row.unit_price is not None and row.minbe is not None else None
            payload = {
                "row": {name: (_encode(value) if name in _NUMBER_COLUMNS else value) for name, value in excel.items()},
                "unit_price": _encode(row.unit_price),
                "currency": row.price_currency,
                "release": _encode(release),
                "fallback": fallback,
            }
            session.add(QuarterlyReportReverseMaterial(
                quarter=record.quarter, run_id=run.id, sort_order=order,
                sap_material_number=row.material, sap_plant_code=row.plant,
                convert_to_oar=eligible, payload=json.dumps(payload),
            ))
            saved += 1
        session.flush()
    record.reverse_frozen_at = datetime.now(timezone.utc)
    session.flush()
    logger.info(
        "i7.reporting.quarterly.reverse_materials_frozen",
        extra={"quarter": record.quarter, "rows": saved, "run_id": run.id if run is not None else None, "fallback": fallback},
    )
    return saved


# --- reading -------------------------------------------------------------------------------------------------


def is_frozen(session: Session, quarter: str) -> bool:
    frozen_at = session.execute(
        select(QuarterlyReportRecord.reverse_frozen_at).where(QuarterlyReportRecord.quarter == quarter)
    ).scalar_one_or_none()
    return frozen_at is not None


@dataclass
class SavedReverse:
    """A report's saved Stock item to OAR rows, ready for the export."""

    run_id: int | None = None
    rows: list[dict] = field(default_factory=list)
    """Excel rows (column name -> value), in the run's order."""
    convert_keys: set[tuple[str, str]] = field(default_factory=set)
    conversions: dict[tuple[str, str], dict] = field(default_factory=dict)
    fallback: bool = False


def load_saved(session: Session, quarter: str) -> SavedReverse:
    out = SavedReverse()
    for item in session.execute(
        select(QuarterlyReportReverseMaterial)
        .where(QuarterlyReportReverseMaterial.quarter == quarter)
        .order_by(QuarterlyReportReverseMaterial.sort_order)
    ).scalars():
        payload = json.loads(item.payload)
        out.run_id = item.run_id
        out.fallback = out.fallback or bool(payload.get("fallback"))
        out.rows.append({name: (_decode(value) if name in _NUMBER_COLUMNS else value) for name, value in payload["row"].items()})
        key = (item.sap_material_number, item.sap_plant_code)
        if item.convert_to_oar:
            out.convert_keys.add(key)
        out.conversions[key] = {
            "unit_price": _decode(payload.get("unit_price")),
            "currency": payload.get("currency"),
            "release": _decode(payload.get("release")),
        }
    return out
