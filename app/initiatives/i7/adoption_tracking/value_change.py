"""What a reorder point / max stock change is worth, for the Adoption Tracking page.

The same rule and sign as the rest of I07's Value change (``schemas.i7.recommendations.working_capital_impact``):
``unit_price * (before - after)``, where *before* is what SAP held when the recommendation was generated. Positive
releases working capital (the value goes down), negative ties more up (it goes up), 0 is no change. ``None`` -- never
0 -- when it cannot be worked out (no price, or a value missing).

Worked out per field, and for two sets of values that the page keeps apart:

* **system recommended** -- what the pipeline generated, before any approver adjustment (the first snapshot in
  ``i7_recommendation_version`` taken after the row was generated; the row itself when nobody adjusted it);
* **adopted in SAP** -- what SAP's MARC holds now.

The ROP and max stock figures are never added together: both measure the same stock, so a total would count it twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.i7_recommendation import Recommendation, RecommendationVersion


def value_change(unit_price: Decimal | None, before: Decimal | None, after: Decimal | None) -> Decimal | None:
    """``unit_price * (before - after)``; ``None`` when any of the three is missing."""
    if unit_price is None or before is None or after is None:
        return None
    return unit_price * (before - after)


@dataclass(frozen=True)
class Values:
    """A reorder point and max stock, each with its value change against the baseline."""

    rop: Decimal | None
    max_stock: Decimal | None
    rop_value_change: Decimal | None
    max_stock_value_change: Decimal | None


def priced(
    unit_price: Decimal | None, before: tuple[Decimal | None, Decimal | None], rop: Decimal | None,
    max_stock: Decimal | None,
) -> Values:
    return Values(
        rop=rop,
        max_stock=max_stock,
        rop_value_change=value_change(unit_price, before[0], rop),
        max_stock_value_change=value_change(unit_price, before[1], max_stock),
    )


def system_recommended(session: Session, rows: list[Recommendation]) -> dict[int, tuple[Decimal | None, Decimal | None]]:
    """``row id -> (rop, max stock)`` as the pipeline generated them, for a page of rows, in one query.

    An adjustment overwrites ``recommended_*`` on the row and keeps the replaced values in ``i7_recommendation_version``.
    So the first snapshot taken after the row was generated holds the generated values. The recommendation id is
    shared by regenerated rows, so a snapshot older than the row belongs to an earlier one and is ignored. With no
    snapshot, nobody adjusted the row, and its own values are the generated ones.
    """
    found: dict[int, tuple[Decimal | None, Decimal | None]] = {
        row.id: (row.recommended_rop, row.recommended_max_stock) for row in rows
    }
    by_label: dict[str, list[Recommendation]] = {}
    for row in rows:
        by_label.setdefault(row.recommendation_id, []).append(row)
    if not by_label:
        return found
    snapshots = session.execute(
        select(RecommendationVersion)
        .where(RecommendationVersion.recommendation_id.in_(list(by_label)))
        .order_by(RecommendationVersion.created_at, RecommendationVersion.id)
    ).scalars().all()
    taken: set[int] = set()
    for snapshot in snapshots:
        for row in by_label.get(snapshot.recommendation_id, []):
            if row.id in taken or row.generated_at is None or snapshot.created_at is None:
                continue
            if _naive(snapshot.created_at) >= _naive(row.generated_at):
                found[row.id] = (snapshot.recommended_rop, snapshot.recommended_max_stock)
                taken.add(row.id)
    return found


def _naive(stamp):
    """Compare stamps whether or not the driver kept their zone (SQLite drops it)."""
    return stamp.replace(tzinfo=None)
