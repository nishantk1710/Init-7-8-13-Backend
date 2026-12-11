"""Responses of ``/api/i13/verdict-preview/*`` (see ``app/models/i13_verdict_preview.py``)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict


class VerdictPreviewRowResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    reservation_number: str
    reservation_item: str
    material: str
    material_description: str | None = None
    plant: str
    raised_on: date | None
    required_by: date | None
    window_months: int | None
    reserved: Decimal
    unit: str | None
    issued: Decimal
    pattern: str | None
    stock_on_day: Decimal | None
    open_po_on_day: Decimal | None
    claimed_same_day: Decimal | None
    available: Decimal | None
    bought_new: Decimal | None
    suggested: Decimal | None
    outcome: str
    verdict: str
    saving_qty: Decimal
    unit_price: Decimal | None
    saving_value: Decimal | None
    saving_reason: str
    reason: str | None


class VerdictPreviewSummaryResponse(BaseModel):
    rows: int
    disagree: int
    with_saving: int
    saving_value: Decimal
    unpriced_with_saving: int
    by_outcome: dict[str, int]
    filter_counts: dict[str, int]
    raised_from: date | None
    raised_to: date | None
    loaded_at: datetime | None
    sources: list[str]
