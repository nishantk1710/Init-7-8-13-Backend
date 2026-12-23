"""More -> Materials: every active material and plant with its stock on hand.

Mounted at ``/api/materials``, outside the initiative prefixes, because the
list covers every material type rather than one initiative's. Read-only. The
rule is in :mod:`app.shared.materials_list`.

- ``GET /materials``: one page, ordered by material then plant -- or by one numeric
  column (``sort`` and ``order``); the filtered total travels in ``X-Total-Count``;
- ``GET /materials/counts``: the totals behind the All / OAR / Non-OAR and
  MRP type choices, and when the list was read;
- ``GET /materials/export.xlsx``: the whole filtered list, not one page.

All three answer 503 with ``Retry-After`` until the list's first read from SAP
lands; that read runs in the background, never in a request.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from io import BytesIO
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from pydantic import BaseModel

from app.api.i13.deps import page
from app.shared import materials_list
from app.shared.materials_list import Classification, Filters, MaterialList, NotLoaded

router = APIRouter(prefix="/materials", tags=["materials"])

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_SEARCH = Query(None, max_length=100, description="Material number prefix, or words in the description")
_PLANT = Query(None, max_length=10)
_CLASSIFICATION = Query(None, description="OAR or NON_OAR; omitted for both")
_MRP_TYPE = Query(None, max_length=4, description="MARC-DISMM, e.g. PD or ND; omitted for every type")
_MOVEMENT = Query(None, description="FAST, SLOW or NON_MOVING (Initiative 13's aging band); omitted for all")
_SORT = Query(None, description="Order by one numeric column: unit_price, reorder_point, maximum_stock or stock_on_hand")
_ORDER = Query("desc", pattern="^(asc|desc)$", description="asc or desc; with sort")
_CRITICALITY = Query(None, max_length=20, description="One criticality tier, e.g. CRITICAL; omitted for every tier")


class MaterialStockResponse(BaseModel):
    material: str
    material_description: str | None
    plant: str
    plant_name: str | None
    classification: Literal["OAR", "NON_OAR"]
    #: MARD-LABST summed over storage locations, as a string so no float
    #: rounding reaches the screen.
    stock_on_hand: Decimal
    unit: str | None
    #: MARC-DISMM.
    mrp_type: str | None
    #: MARC-MINBE and MARC-MABST, as strings like stock on hand.
    reorder_point: Decimal | None
    maximum_stock: Decimal | None
    #: The criticality tier from MARC (MAABC / TMABC), e.g. ``CRITICAL``.
    criticality: str | None
    #: Initiative 13's aging band; null when the movement history could not be read.
    movement: Literal["FAST", "SLOW", "NON_MOVING"] | None
    #: Replacement price per unit in ZAR, as Initiative 7 stages it; null when there is none.
    unit_price: Decimal | None


class MaterialCountsResponse(BaseModel):
    total: int
    oar: int
    non_oar: int
    #: False while the movement bands are still loading (the NM / SM / FM counts are 0 until then).
    movement_ready: bool
    #: Rows per movement band.
    fast: int
    slow: int
    non_moving: int
    #: ``{MRP type: rows}``, in MRP type order.
    mrp_types: dict[str, int]
    #: ``{criticality tier: rows}``.
    criticalities: dict[str, int]
    #: When MARC/MARD/MARA were read for the list being served.
    loaded_at: datetime


def _filters(
    search: str | None,
    plant: str | None,
    classification: Classification | None,
    mrp_type: str | None,
    criticality: str | None,
    movement: str | None,
) -> Filters:
    return Filters(
        search=search,
        plant=plant,
        classification=classification,
        mrp_type=mrp_type,
        criticality=criticality,
        movement=movement,
    )


@router.get("", response_model=list[MaterialStockResponse])
def list_materials(
    response: Response,
    search: str | None = _SEARCH,
    plant: str | None = _PLANT,
    classification: Classification | None = _CLASSIFICATION,
    mrp_type: str | None = _MRP_TYPE,
    criticality: str | None = _CRITICALITY,
    movement: str | None = _MOVEMENT,
    sort: str | None = _SORT,
    order: str = _ORDER,
    limit: int = Query(25, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> list[MaterialStockResponse]:
    rows = materials_list.matching(
        _loaded().rows, _filters(search, plant, classification, mrp_type, criticality, movement)
    )
    rows = materials_list.sorted_rows(rows, sort, descending=order == "desc")
    shown = page(rows, response, limit=limit, offset=offset)
    names = materials_list.descriptions(shown)
    return [_response(row, names) for row in shown]


@router.get("/counts", response_model=MaterialCountsResponse)
def count_materials(
    search: str | None = _SEARCH,
    plant: str | None = _PLANT,
    classification: Classification | None = _CLASSIFICATION,
    mrp_type: str | None = _MRP_TYPE,
    criticality: str | None = _CRITICALITY,
    movement: str | None = _MOVEMENT,
) -> MaterialCountsResponse:
    """The totals the All / OAR / Non-OAR / NM / SM / FM, MRP type and
    criticality choices offer: each follows every filter but its own."""
    loaded = _loaded()
    totals = materials_list.counts(
        loaded.rows,
        _filters(search, plant, classification, mrp_type, criticality, movement),
        movement_ready=loaded.movement_ready,
    )
    return MaterialCountsResponse(
        total=totals.total,
        oar=totals.oar,
        non_oar=totals.non_oar,
        movement_ready=totals.movement_ready,
        fast=totals.fast,
        slow=totals.slow,
        non_moving=totals.non_moving,
        mrp_types=totals.mrp_types,
        criticalities=totals.criticalities,
        loaded_at=loaded.loaded_at,
    )


@router.get("/export.xlsx")
def export_materials(
    search: str | None = _SEARCH,
    plant: str | None = _PLANT,
    classification: Classification | None = _CLASSIFICATION,
    mrp_type: str | None = _MRP_TYPE,
    criticality: str | None = _CRITICALITY,
    movement: str | None = _MOVEMENT,
    sort: str | None = _SORT,
    order: str = _ORDER,
) -> Response:
    loaded = _loaded()
    rows = materials_list.matching(
        loaded.rows, _filters(search, plant, classification, mrp_type, criticality, movement)
    )
    rows = materials_list.sorted_rows(rows, sort, descending=order == "desc")
    names = materials_list.descriptions(rows)

    # Write-only: rows stream to the file instead of building every cell
    # object first, which matters at tens of thousands of rows.
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Materials")
    sheet.append(
        [
            "Material Number",
            "Material Description",
            "Plant",
            "Plant name",
            "MRP type",
            "Criticality",
            "Current ROP",
            "Max stock",
            "Unit price (ZAR)",
            "Classification",
            "Stock on hand",
        ]
    )
    for row in rows:
        sheet.append(
            [
                row.material,
                materials_list.description_of(row, names),
                row.plant,
                row.plant_name,
                row.mrp_type,
                row.criticality.title() if row.criticality else None,
                row.reorder_point,
                row.maximum_stock,
                row.unit_price,
                _classification_label(row),
                _stock_cell(sheet, row),
            ]
        )
    out = BytesIO()
    book.save(out)
    filename = f"materials-stock-{loaded.loaded_at:%Y-%m-%d}.xlsx"
    return Response(
        content=out.getvalue(),
        media_type=XLSX,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


#: Seconds a client is told to wait before asking again while the list loads.
RETRY_AFTER_SECONDS = 30


def _loaded() -> MaterialList:
    try:
        return materials_list.current()
    except NotLoaded as not_loaded:
        detail = (
            "The materials list could not be read from SAP. It is tried again in a minute."
            if not_loaded.failed
            else "The materials list is still loading from SAP. Try again in a minute."
        )
        raise HTTPException(status_code=503, detail=detail, headers={"Retry-After": str(RETRY_AFTER_SECONDS)}) from None


def _stock_cell(sheet, row: materials_list.MaterialStock) -> WriteOnlyCell:
    """Stock on hand as a number that reads ``573,623 KG``: the unit is in the
    cell's number format, so the value stays numeric (sums, sorts, filters)."""
    cell = WriteOnlyCell(sheet, value=row.stock_on_hand)
    unit = (row.unit or "").replace('"', "").strip()
    if unit:
        whole = row.stock_on_hand == row.stock_on_hand.to_integral_value()
        cell.number_format = f'#,##0" {unit}"' if whole else f'#,##0.0##" {unit}"'
    return cell


MOVEMENT_LABEL = {"FAST": "Fast moving", "SLOW": "Slow moving", "NON_MOVING": "Non-moving"}


def _classification_label(row: materials_list.MaterialStock) -> str:
    """``OAR → Non moving`` -- what the page's Classification column reads."""
    label = _label(row.classification)
    moving = MOVEMENT_LABEL.get(row.movement or "")
    return f"{label} → {moving}" if moving else label


def _label(classification: Classification) -> str:
    return "OAR" if classification is Classification.OAR else "Non-OAR"


def _response(row: materials_list.MaterialStock, names: dict[str, str]) -> MaterialStockResponse:
    return MaterialStockResponse(
        material=row.material,
        material_description=materials_list.description_of(row, names),
        plant=row.plant,
        plant_name=row.plant_name,
        classification=row.classification.value,
        stock_on_hand=row.stock_on_hand,
        unit=row.unit,
        mrp_type=row.mrp_type,
        reorder_point=row.reorder_point,
        maximum_stock=row.maximum_stock,
        criticality=row.criticality,
        movement=row.movement,
        unit_price=row.unit_price,
    )
