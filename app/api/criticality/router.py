"""Criticality: the materials list (read from SAP's MARC table) and the legacy monthly-report upload.

``GET /criticality/materials`` is what the Criticality page reads: every material-plant's tier from MARC's
``MAABC`` / ``TMABC``. The report upload routes remain for the ZMM065 fallback source but the page no longer
uses them.

Errors are plain ``HTTPException(detail=<sentence>)``, not the I07 error
envelope: the frontend's API client shows ``detail`` to the uploader, and a
sentence is what it can show.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.criticality import CriticalityNotLoadedError, CriticalityTier

from app.api.deps import Actor, get_current_actor
from app.core.db import get_db
from app.integrations.criticality import reports
from app.initiatives.i7 import oar_flags
from app.integrations.criticality import marc
from app.integrations.criticality.report_parser import CriticalityReportError, parse_month, parse_report
from app.shared import materials_list
from app.shared.plant_scope import IN_SCOPE_PLANTS, plant_name

router = APIRouter(prefix="/criticality", tags=["criticality"])

#: Same ceiling as the other workbook upload.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


class PlantResponse(BaseModel):
    code: str
    name: str
    #: The plant's current report month, or ``None`` before anything is loaded.
    current_month: date | None
    materials: int


class UploadResponse(BaseModel):
    id: int
    plant: str
    plant_name: str
    report_month: date
    file_name: str
    #: ``upload`` or ``july_delivery``.
    source: str
    #: ``None`` for the July delivery.
    uploaded_by: str | None
    uploaded_at: datetime
    row_count: int
    #: ``current``, ``previous`` or ``replaced``.
    status: str


class UploadStatsResponse(BaseModel):
    rows_read: int
    tiers: int
    duplicates: int
    blank_tiers: int
    skipped_blank_material: int
    #: The plant the file itself named. Always equals the plant picked -- a
    #: different one is refused -- and returned so the page can say so.
    file_plant: str


class UploadResultResponse(BaseModel):
    upload: UploadResponse
    stats: UploadStatsResponse
    #: Whether this upload's month is now the plant's current report. False for
    #: a back-dated month, which only fills what newer reports leave out.
    is_current: bool
    current_month: date
    replaced_upload_id: int | None
    file_stored: bool


def _entry(entry: reports.UploadEntry) -> UploadResponse:
    upload = entry.upload
    return UploadResponse(
        id=upload.id,
        plant=upload.plant,
        plant_name=plant_name(upload.plant),
        report_month=upload.report_month,
        file_name=upload.file_name,
        source=upload.source,
        uploaded_by=upload.uploaded_by,
        uploaded_at=upload.uploaded_at,
        row_count=upload.row_count,
        status=entry.status,
    )


def _require_plant(code: str) -> str:
    plant = (code or "").strip()
    if plant not in IN_SCOPE_PLANTS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Plant {code!r} is not one of the platform's plants ({', '.join(IN_SCOPE_PLANTS)}).",
        )
    return plant


@router.get("/plants", response_model=list[PlantResponse])
def get_plants(db: Session = Depends(get_db)) -> list[PlantResponse]:
    """The plants a report can be uploaded for, with each one's current month."""
    current = reports.current_by_plant(db)
    materials = reports.materials_by_plant(db)
    return [
        PlantResponse(
            code=code,
            name=plant_name(code),
            current_month=current[code].report_month if code in current else None,
            materials=materials.get(code, 0),
        )
        for code in IN_SCOPE_PLANTS
    ]


@router.get("/uploads", response_model=list[UploadResponse])
def get_uploads(plant: str | None = None, db: Session = Depends(get_db)) -> list[UploadResponse]:
    """Every upload, newest month first, with ``status`` -- ``current`` is the
    one per plant every initiative reads from."""
    return [_entry(entry) for entry in reports.list_uploads(db, plant.strip() if plant else None)]


@router.post("/uploads", response_model=UploadResultResponse, status_code=status.HTTP_201_CREATED)
def upload_report(
    plant: str = Form(..., description="The plant the report was run for"),
    report_month: str = Form(..., description="YYYY-MM, the month the report is for"),
    file: UploadFile = File(..., description="That plant's criticality report, .xlsx"),
    replace: bool = Form(False, description="Replace an earlier upload for the same plant and month"),
    db: Session = Depends(get_db),
    actor: Actor = Depends(get_current_actor),
) -> UploadResultResponse:
    """Store one month's report for one plant. It becomes current at once if
    its month is the newest the plant has. 409 when that plant and month is
    already uploaded and ``replace`` is not set; 422 when the file is not a
    usable report for the plant picked."""
    plant = _require_plant(plant)
    file_name = file.filename or "criticality-report.xlsx"
    if not file_name.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{file_name} is not an Excel workbook; upload the report as .xlsx.",
        )
    handle = file.file
    handle.seek(0, 2)
    size = handle.tell()
    handle.seek(0)
    if size > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"{file_name} is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
        )

    try:
        month = parse_month(report_month)
        # Refuse a duplicate before reading the workbook or archiving it.
        if not replace:
            same_month = [u for u in reports.effective_uploads(db, plant) if u.report_month == month]
            if same_month:
                raise reports.DuplicateMonthError(same_month[0])
        parsed = parse_report(handle, plant=plant)
        digest = reports.sha256_of(handle)
        storage_key = reports.keep_original(handle, plant=plant, report_month=month, file_name=file_name)
        stored = reports.store_upload(
            db,
            parsed,
            report_month=month,
            file_name=file_name,
            uploaded_by=actor.id,
            replace=replace,
            sha256=digest,
            storage_key=storage_key,
        )
    except reports.DuplicateMonthError as duplicate:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(duplicate)) from None
    except CriticalityReportError as error:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(error)) from None

    entry = next(e for e in reports.list_uploads(db, plant) if e.upload.id == stored.upload.id)
    return UploadResultResponse(
        upload=_entry(entry),
        stats=UploadStatsResponse(
            rows_read=parsed.rows_read,
            tiers=len(parsed.tiers),
            duplicates=parsed.duplicate_rows,
            blank_tiers=parsed.blank_tiers,
            skipped_blank_material=parsed.skipped_blank_material,
            file_plant=parsed.plant,
        ),
        is_current=stored.is_current,
        current_month=stored.current_month,
        replaced_upload_id=stored.replaced.id if stored.replaced else None,
        file_stored=storage_key is not None,
    )


# --- The materials list: the Materials page's rows, with the criticality MARC states --------------------------------


class CriticalityMaterial(BaseModel):
    material: str
    description: str | None
    plant: str
    plant_name: str
    #: One of the seven tiers, or ``None`` when MARC holds a code the platform does not recognise.
    criticality: str | None
    #: MARC's ``MAABC`` letter as delivered, ``None`` when blank.
    code: str | None
    #: Both ``MAABC`` and ``TMABC`` were blank; the tier shown is NORMAL by VZI's rule.
    blank_in_sap: bool
    #: Stock on hand, exactly as the Materials page shows it (MARD unrestricted summed over storage locations;
    #: 0 where the material has no MARD row yet) and its unit (MARA base unit).
    stock: Decimal
    unit: str | None
    #: ``OAR`` / ``NON_OAR`` by I07's rule (MARC DISMM in ``i7_oar_mrp_types``); ``None`` if it cannot decide.
    classification: Literal["OAR", "NON_OAR"] | None


class ClassificationCounts(BaseModel):
    """The All / OAR / Non-OAR choice's counts: every filter but the classification."""

    total: int
    oar: int
    non_oar: int


class TierCount(BaseModel):
    criticality: str | None
    count: int


class CriticalityMaterialsResponse(BaseModel):
    items: list[CriticalityMaterial]
    total: int
    page: int
    page_size: int
    #: Counts per tier under every filter but the criticality one.
    by_tier: list[TierCount]
    classification_counts: ClassificationCounts


#: Seconds a client is told to wait before asking again while the materials list loads (the Materials page's value).
RETRY_AFTER_SECONDS = 30


@router.get("/materials", response_model=CriticalityMaterialsResponse)
def get_materials(
    db: Session = Depends(get_db),
    search: Annotated[str | None, Query(description="Material number or description")] = None,
    plant: Annotated[str | None, Query(description="1300 or 1500")] = None,
    criticality: Annotated[str | None, Query(description="One tier, e.g. DORMANT")] = None,
    classification: Annotated[
        Literal["OAR", "NON_OAR"] | None, Query(description="OAR or NON_OAR, by I07's OAR rule")
    ] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
) -> CriticalityMaterialsResponse:
    """The same material-plants as the Materials page -- with the same stock on hand, unit and description -- and
    for each the criticality SAP holds on MARC and whether it is OAR by I07's rule."""
    tier_filter = None
    if criticality and criticality.strip():
        tier_filter = criticality.strip().upper()
        if tier_filter not in {tier.value for tier in CriticalityTier}:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unknown criticality {criticality!r}; expected one of {', '.join(t.value for t in CriticalityTier)}.",
            )
    plant_filter = _require_plant(plant) if plant and plant.strip() else None

    try:
        loaded = materials_list.current()
    except materials_list.NotLoaded as not_loaded:
        detail = (
            "The materials list could not be read from SAP. It is tried again in a minute."
            if not_loaded.failed
            else "The materials list is still loading from SAP. Try again in a minute."
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail, headers={"Retry-After": str(RETRY_AFTER_SECONDS)}
        ) from None
    try:
        known = marc.all_entries(db)
    except CriticalityNotLoadedError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Criticality is not loaded yet: no MARC row carries MAABC / TMABC.",
        ) from None
    oar = oar_flags.oar_flags(db)

    rows = materials_list.matching(loaded.rows, materials_list.Filters(search=search, plant=plant_filter))
    unknown = marc.MarcEntry(tier=None, code=None, blank_in_sap=False)

    def entry(row: materials_list.MaterialStock) -> marc.MarcEntry:
        return known.get((row.material.strip(), row.plant.strip()), unknown)

    def tier_of(row: materials_list.MaterialStock) -> str | None:
        tier = entry(row).tier
        return tier.value if tier else None

    def class_of(row: materials_list.MaterialStock) -> str | None:
        flag = oar.get((row.material.strip(), row.plant.strip()))
        return None if flag is None else ("OAR" if flag else "NON_OAR")

    # Each count follows every filter but its own, so picking a tier never zeroes the other tiers, and the same for
    # the OAR / Non-OAR choice.
    by_class = [r for r in rows if classification is None or class_of(r) == classification]
    by_tier_rows = [r for r in rows if tier_filter is None or tier_of(r) == tier_filter]

    counts: dict[str | None, int] = {}
    for row in by_class:
        counts[tier_of(row)] = counts.get(tier_of(row), 0) + 1
    by_tier = sorted(
        (TierCount(criticality=key, count=count) for key, count in counts.items()),
        key=lambda item: (item.criticality is None, item.criticality or ""),
    )
    oar_count = sum(1 for r in by_tier_rows if class_of(r) == "OAR")
    non_oar_count = sum(1 for r in by_tier_rows if class_of(r) == "NON_OAR")

    rows = [r for r in by_class if tier_filter is None or tier_of(r) == tier_filter]
    shown = rows[(page - 1) * page_size : page * page_size]
    names = materials_list.descriptions(shown)
    return CriticalityMaterialsResponse(
        items=[
            CriticalityMaterial(
                material=row.material,
                description=materials_list.description_of(row, names),
                plant=row.plant,
                plant_name=plant_name(row.plant),
                criticality=entry(row).tier.value if entry(row).tier else None,
                code=entry(row).code,
                blank_in_sap=entry(row).blank_in_sap,
                stock=row.stock_on_hand,
                unit=row.unit,
                classification=class_of(row),
            )
            for row in shown
        ],
        total=len(rows),
        page=page,
        page_size=page_size,
        by_tier=by_tier,
        classification_counts=ClassificationCounts(total=len(by_tier_rows), oar=oar_count, non_oar=non_oar_count),
    )


__all__ = ["MAX_UPLOAD_BYTES", "router"]
