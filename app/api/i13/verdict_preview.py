"""``/api/i13/verdict-preview/*``: the OAR Verdict worked out on prod, for the
Ledger's Reservations tab.

* ``GET /verdict-preview/summary`` -- the two cards and the Verdict filter's counts.
* ``GET /verdict-preview/rows?verdict=...`` -- one filter's rows, biggest saving first.
* ``GET /verdict-preview/lookup?keys=R/I,R/I`` -- the rows for a ledger page's items.

**Only while ``I13_VERDICT_PREVIEW_ENABLED`` is on** (otherwise 404, and the
tab looks as it always has). Reads ``i13_verdict_preview`` only; no existing
route or table changes. See ``app/models/i13_verdict_preview.py``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.api.i13.deps import with_material_names
from app.core.config import get_settings
from app.core.db import get_db
from app.initiatives.i13.verdict_preview import store
from app.schemas.i13_verdict_preview import VerdictPreviewRowResponse, VerdictPreviewSummaryResponse

router = APIRouter()

MAX_KEYS = 200


def _enabled() -> None:
    if not get_settings().i13_verdict_preview_enabled:
        raise HTTPException(status_code=404, detail="The verdict preview is off (I13_VERDICT_PREVIEW_ENABLED).")


@router.get("/verdict-preview/summary", response_model=VerdictPreviewSummaryResponse, dependencies=[Depends(_enabled)])
def verdict_preview_summary(db: Session = Depends(get_db)) -> VerdictPreviewSummaryResponse:
    """404 as well when nothing is loaded: the tab then shows no cards."""
    found = store.summary(db)
    if found is None:
        raise HTTPException(status_code=404, detail="No verdict preview is loaded.")
    return VerdictPreviewSummaryResponse(**found)


@router.get("/verdict-preview/rows", response_model=list[VerdictPreviewRowResponse], dependencies=[Depends(_enabled)])
@with_material_names()
def verdict_preview_rows(
    response: Response,
    verdict: str = Query(..., description=f"One of: {', '.join(store.FILTERS)}"),
    plant: str | None = Query(None),
    material: str | None = Query(None),
    reservation_number: str | None = Query(None),
    limit: int = Query(25, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> list[VerdictPreviewRowResponse]:
    if verdict not in store.FILTERS:
        raise HTTPException(status_code=422, detail=f"verdict must be one of: {', '.join(store.FILTERS)}")
    found, total = store.rows(
        db, verdict=verdict, plant=plant, material=material, reservation_number=reservation_number,
        limit=limit, offset=offset,
    )
    response.headers["X-Total-Count"] = str(total)
    return [VerdictPreviewRowResponse.model_validate(r) for r in found]


@router.get("/verdict-preview/lookup", response_model=list[VerdictPreviewRowResponse], dependencies=[Depends(_enabled)])
@with_material_names()
def verdict_preview_lookup(
    keys: str = Query(..., description="Reservation items as number/item, comma-separated (a ledger page's)."),
    db: Session = Depends(get_db),
) -> list[VerdictPreviewRowResponse]:
    pairs = []
    for raw in keys.split(","):
        number, _, item = raw.strip().partition("/")
        if number and item:
            pairs.append((number.strip(), item.strip()))
    if len(pairs) > MAX_KEYS:
        raise HTTPException(status_code=422, detail=f"At most {MAX_KEYS} keys.")
    return [VerdictPreviewRowResponse.model_validate(r) for r in store.lookup(db, pairs)]
