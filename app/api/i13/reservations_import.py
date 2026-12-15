"""``GET /api/i13/reservations-import/summary``: the Reservations tab's cards
over the imported copy of another environment's ledger (``?source=prod``),
with the list's own filters -- see ``app/initiatives/i13/reservations_import``.

404 while ``I13_RESERVATIONS_IMPORT_ENABLED`` is off or nothing is loaded: the
tab then shows the live ledger with no saving cards, as it always has.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.i13.deps import CreatedRange, created_range
from app.api.i13.reservation_ledger import _import_run, import_filters
from app.core.db import get_db
from app.initiatives.i13.reservations_import import store

router = APIRouter()


class ReservationsImportSummaryResponse(BaseModel):
    source: str
    exported_at: datetime | None
    sap_as_of: date | None
    snapshot_built_at: datetime | None
    snapshot_version: int | None
    loaded_at: datetime | None
    sized_from: date | None
    sized_to: date | None
    rows: int
    non_ai_items: int
    non_ai_with_saving: int
    non_ai_saving_value: Decimal
    non_ai_unpriced: int
    ai_items: int
    ai_with_saving: int
    ai_saving_value: Decimal
    ai_unpriced: int
    filter_counts: dict[str, int]


@router.get("/reservations-import/summary", response_model=ReservationsImportSummaryResponse)
def reservations_import_summary(
    source: str = Query("prod"),
    material: str | None = Query(None),
    plant: str | None = Query(None),
    reservation_number: str | None = Query(None),
    pr_number: str | None = Query(None),
    lifecycle_status: str | None = Query(None),
    session_id: str | None = Query(None),
    ai: bool | None = Query(None),
    verdict: str | None = Query(None),
    created: CreatedRange = Depends(created_range),
    db: Session = Depends(get_db),
) -> ReservationsImportSummaryResponse:
    if verdict and verdict not in store.FILTERS:
        raise HTTPException(status_code=422, detail=f"verdict must be one of: {', '.join(store.FILTERS)}")
    run = _import_run(db, source)
    filters = import_filters(material, plant, reservation_number, pr_number, lifecycle_status, session_id, ai, created, verdict)
    found = store.summary(db, run, filters)
    for key in ("exported_at", "snapshot_built_at", "loaded_at"):
        # Stored in UTC; a driver that drops the offset must not make it local time.
        if isinstance(found[key], datetime) and found[key].tzinfo is None:
            found[key] = found[key].replace(tzinfo=timezone.utc)
    return ReservationsImportSummaryResponse(**found)
