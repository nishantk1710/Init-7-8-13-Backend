"""GET /api/i13/non-ai-suggestion/* -- "AI on the day" for Non-AI OAR
reservations: the card's totals and one item's working.

Read from ``i13_non_ai_suggestion`` only (filled after detection, see
``app.initiatives.i13.non_ai_suggestion``); nothing is worked out per request.
Off (``enabled: false`` / 404) unless I13_NON_AI_SUGGESTION_ENABLED.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.initiatives.i13.non_ai_suggestion import store
from app.models.i13_non_ai_suggestion import NonAiSuggestionRecord
from app.schemas.i13 import AiOnTheDayBrief, AiOnTheDayDetail, AiOnTheDayTotals

router = APIRouter()

Key = tuple[str, str]


def enabled() -> bool:
    return get_settings().i13_non_ai_suggestion_enabled


def _go_live() -> date | None:
    raw = (get_settings().i13_assistant_go_live_date or "").strip()
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def briefs_for(db: Session, keys: list[Key]) -> Mapping[Key, AiOnTheDayBrief]:
    """The ledger column for one page of rows; empty when the flag is off."""
    if not enabled() or not keys:
        return {}
    return {key: AiOnTheDayBrief.model_validate(row) for key, row in store.by_keys(db, keys).items()}


def detail_of(row: NonAiSuggestionRecord) -> AiOnTheDayDetail:
    workings = json.loads(row.workings_json or "{}")
    data = {c.name: getattr(row, c.name) for c in NonAiSuggestionRecord.__table__.columns}
    data.update(
        series=json.loads(row.series_json or "[]"),
        stock_today=workings.get("stock_today"),
        moves_after=workings.get("moves_after", []),
        po_lines=workings.get("po_lines", []),
    )
    return AiOnTheDayDetail.model_validate(data)


@router.get("/non-ai-suggestion/summary", response_model=AiOnTheDayTotals)
def non_ai_suggestion_summary(
    material: str | None = Query(None),
    plant: str | None = Query(None),
    db: Session = Depends(get_db),
) -> AiOnTheDayTotals:
    """The card: how many Non-AI items were sized, how each came out, and the possible saving."""
    if not enabled():
        return AiOnTheDayTotals(enabled=False)
    t = store.totals(db, material=material.strip() if material else None, plant=plant.strip() if plant else None)
    return AiOnTheDayTotals(enabled=True, go_live_date=_go_live(), **t.__dict__)


@router.get("/non-ai-suggestion/{reservation_number}/{reservation_item}", response_model=AiOnTheDayDetail)
def non_ai_suggestion_detail(
    reservation_number: str, reservation_item: str, db: Session = Depends(get_db)
) -> AiOnTheDayDetail:
    """The side panel "How this was worked out" for one reservation item."""
    row = store.one(db, (reservation_number.strip(), reservation_item.strip())) if enabled() else None
    if row is None:
        raise HTTPException(status_code=404, detail="Not sized: not a Non-AI OAR reservation, or not sized yet")
    return detail_of(row)
