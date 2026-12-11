"""The Min-Max -> OAR conversion requests as a queue: the newest request of each material-plant, across materials.

The Action Center and the Pipeline page need "which conversion requests are waiting, and on whom" for every material
at once; ``service.latest_request`` answers that for one. Read-only: nothing here changes a request or calls SAP.

One row per material-plant -- its newest request -- so a material that was rejected and asked for again appears once,
as the new request. Rows are ordered by when they last moved, newest first.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.i7_reverse import ReverseConversionRequest, ReverseRecommendation


@dataclass(frozen=True)
class QueueRow:
    request: ReverseConversionRequest
    description: str | None
    """The material's description from the recommendation the request was raised for."""
    criticality: str | None = None
    current_rop: Decimal | None = None
    """MARC MINBE as the recommendation saw it: the reorder point the conversion would set to zero."""
    current_max_stock: Decimal | None = None
    """MARC MABST as the recommendation saw it: the maximum stock the conversion would set to zero."""
    rop_value: Decimal | None = None
    """Reorder point x unit price, in ZAR: the working capital the conversion would release. None when the price is
    missing or not counted in rand."""


@dataclass(frozen=True)
class QueuePage:
    rows: list[QueueRow]
    total: int
    """Requests matching the status filter (all pages)."""
    counts: dict[str, int]
    """Newest requests per status, over every status -- not narrowed by the filter."""


def _newest_ids():
    return (
        select(func.max(ReverseConversionRequest.id).label("id"))
        .group_by(ReverseConversionRequest.sap_material_number, ReverseConversionRequest.sap_plant_code)
        .subquery()
    )


def _row(request: ReverseConversionRequest, rec: ReverseRecommendation | None) -> QueueRow:
    if rec is None:
        return QueueRow(request=request, description=None)
    rop_value = (
        rec.minbe * rec.unit_price
        if rec.minbe is not None and rec.unit_price is not None and rec.value_currency
        else None
    )
    return QueueRow(
        request=request,
        description=rec.description,
        criticality=rec.criticality,
        current_rop=rec.minbe,
        current_max_stock=rec.mabst,
        rop_value=rop_value,
    )


def list_requests(
    session: Session,
    *,
    statuses: list[str] | None = None,
    page: int = 1,
    page_size: int = 50,
) -> QueuePage:
    """The newest request of each material-plant, optionally only those in ``statuses``, one page of them."""
    newest = _newest_ids()
    base = select(ReverseConversionRequest).join(newest, newest.c.id == ReverseConversionRequest.id)

    counts = {
        status: int(count)
        for status, count in session.execute(
            select(ReverseConversionRequest.status, func.count())
            .join(newest, newest.c.id == ReverseConversionRequest.id)
            .group_by(ReverseConversionRequest.status)
        )
    }

    narrowed = base.where(ReverseConversionRequest.status.in_(statuses)) if statuses else base
    total = session.execute(select(func.count()).select_from(narrowed.subquery())).scalar_one()
    requests = list(
        session.scalars(
            narrowed.order_by(ReverseConversionRequest.updated_at.desc(), ReverseConversionRequest.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )

    figures: dict[tuple[int, str, str], ReverseRecommendation] = {}
    run_ids = sorted({request.run_id for request in requests if request.run_id is not None})
    if run_ids:
        materials = sorted({request.sap_material_number for request in requests})
        for recommendation in session.scalars(
            select(ReverseRecommendation).where(
                ReverseRecommendation.run_id.in_(run_ids), ReverseRecommendation.sap_material_number.in_(materials)
            )
        ):
            figures[(recommendation.run_id, recommendation.sap_material_number, recommendation.sap_plant_code)] = (
                recommendation
            )

    return QueuePage(
        rows=[_row(request, figures.get((request.run_id, request.sap_material_number, request.sap_plant_code)))
              for request in requests],
        total=int(total),
        counts=counts,
    )
