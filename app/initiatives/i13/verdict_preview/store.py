"""Load a prod preview CSV into ``i13_verdict_preview``; the reads its routes serve.

The table holds results only -- one row per reservation item. The CSV is the
one ``python -m app.initiatives.i13.non_ai_suggestion preview --out X.csv``
writes against prod; each row is judged (``rule.judge``) as it is loaded, so
the screen only displays.
"""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import delete, func, or_, select, tuple_
from sqlalchemy.orm import Session

from app.models.i13_verdict_preview import VerdictPreviewRow
from app.initiatives.i13.verdict_preview import rule

#: The ``?verdict=`` values the Reservations tab filters by.
#: "disagree" = could have saved; "covered" / "justified" / "same-higher" split
#: "no-concern" by why the assistant agrees.
FILTERS = (
    "disagree",
    "covered",
    "justified",
    "same-higher",
    "no-concern",
    "guide",
    "not-enough",
)


def _dec(text: str | None) -> Decimal | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _day(text: str | None) -> date | None:
    text = (text or "").strip()
    try:
        return date.fromisoformat(text[:10]) if text else None
    except ValueError:
        return None


def _int(text: str | None) -> int | None:
    value = _dec(text)
    return int(value) if value is not None else None


def excluded(material: str, prefixes: tuple[str, ...]) -> bool:
    bare = (material or "").strip().lstrip("0")
    return any(p and bare.startswith(p) for p in prefixes)


@dataclass
class LoadResult:
    loaded: int = 0
    left_out: int = 0
    skipped: int = 0
    outcomes: Counter = field(default_factory=Counter)
    with_saving: int = 0
    saving_value: Decimal = Decimal(0)


def rows_from_csv(path: Path, prefixes: tuple[str, ...], result: LoadResult) -> list[VerdictPreviewRow]:
    out: dict[tuple[str, str], VerdictPreviewRow] = {}
    with path.open(newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            number, item = (r.get("reservation") or "").strip(), (r.get("item") or "").strip()
            outcome = (r.get("outcome") or "").strip()
            reserved = _dec(r.get("reserved"))
            if not number or not item or outcome not in rule.OUTCOMES or reserved is None:
                result.skipped += 1
                continue
            material = (r.get("material") or "").strip()
            if excluded(material, prefixes):
                result.left_out += 1
                continue
            issued = _dec(r.get("issued_so_far")) or Decimal(0)
            suggested = _dec(r.get("suggested"))
            stock, po, claimed = _dec(r.get("stock_on_day")), _dec(r.get("open_po_on_day")), _dec(r.get("claimed_same_day"))
            price = _dec(r.get("unit_price"))
            j = rule.judge(
                outcome=outcome, reserved=reserved, suggested=suggested, issued=issued, stock_on_day=stock,
                open_po_on_day=po, claimed_same_day=claimed, unit_price=price,
            )
            out[(number, item)] = VerdictPreviewRow(
                reservation_number=number, reservation_item=item, material=material,
                plant=(r.get("plant") or "").strip(), raised_on=_day(r.get("raised_on")),
                required_by=_day(r.get("required_by")), window_months=_int(r.get("window_months")),
                reserved=reserved, unit=(r.get("unit") or "").strip() or None, issued=issued,
                pattern=(r.get("pattern") or "").strip() or None, stock_on_day=stock, open_po_on_day=po,
                claimed_same_day=claimed, available=j.available, bought_new=j.bought_new, suggested=suggested,
                outcome=outcome, verdict=j.verdict, saving_qty=j.saving_qty, unit_price=price,
                saving_value=j.saving_value, saving_reason=j.saving_reason,
                reason=(r.get("reason") or "").strip() or None, source_file=path.name[:200],
            )
    rows = list(out.values())
    for row in rows:
        result.outcomes[row.outcome] += 1
        if row.saving_qty > 0:
            result.with_saving += 1
            result.saving_value += row.saving_value or 0
    result.loaded = len(rows)
    return rows


def load(db: Session, path: Path, prefixes: tuple[str, ...]) -> LoadResult:
    """Replace the table's rows with ``path``'s, in one transaction."""
    result = LoadResult()
    rows = rows_from_csv(path, prefixes, result)
    db.execute(delete(VerdictPreviewRow))
    db.add_all(rows)
    db.commit()
    return result


def clear(db: Session) -> int:
    n = db.execute(delete(VerdictPreviewRow)).rowcount or 0
    db.commit()
    return n


def _filter_clause(name: str):
    R = VerdictPreviewRow
    return {
        "disagree": R.verdict == rule.WE_DISAGREE,
        "covered": (R.verdict == rule.NO_CONCERN) & (R.outcome == rule.AI_LOWER) & (R.bought_new <= 0),
        "justified": (R.verdict == rule.NO_CONCERN) & (R.outcome == rule.AI_LOWER) & (R.bought_new > 0),
        "same-higher": R.outcome.in_((rule.SAME, rule.AI_HIGHER)),
        "no-concern": R.verdict == rule.NO_CONCERN,
        "guide": R.outcome == rule.GUIDE_ONLY,
        "not-enough": R.verdict == rule.NOT_ENOUGH_TO_TELL,
    }[name]


def summary(db: Session) -> dict | None:
    """The cards and the filter counts, over every row. None when empty."""
    R = VerdictPreviewRow
    total = db.scalar(select(func.count()).select_from(R)) or 0
    if not total:
        return None
    by_outcome = {o: 0 for o in rule.OUTCOMES}
    for outcome, n in db.execute(select(R.outcome, func.count()).group_by(R.outcome)):
        by_outcome[outcome] = n
    counts = {name: db.scalar(select(func.count()).select_from(R).where(_filter_clause(name))) or 0 for name in FILTERS}
    saving = select(func.count(), func.sum(R.saving_value)).where(R.saving_qty > 0)
    with_saving, value = db.execute(saving).one()
    unpriced = db.scalar(select(func.count()).select_from(R).where(R.saving_qty > 0, R.saving_value.is_(None))) or 0
    first, last, loaded_at = db.execute(select(func.min(R.raised_on), func.max(R.raised_on), func.max(R.loaded_at))).one()
    sources = sorted(s for (s,) in db.execute(select(R.source_file).distinct()))
    return {
        "rows": total,
        "disagree": counts["disagree"],
        "with_saving": with_saving or 0,
        "saving_value": value or Decimal(0),
        "unpriced_with_saving": unpriced,
        "by_outcome": by_outcome,
        "filter_counts": counts,
        "raised_from": first,
        "raised_to": last,
        "loaded_at": loaded_at,
        "sources": sources,
    }


def rows(
    db: Session,
    *,
    verdict: str,
    plant: str | None = None,
    material: str | None = None,
    reservation_number: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> tuple[list[VerdictPreviewRow], int]:
    """One filter's rows, biggest saving first, then newest raised."""
    R = VerdictPreviewRow
    query = select(R).where(_filter_clause(verdict))
    if plant:
        query = query.where(R.plant == plant.strip())
    if material:
        query = query.where(R.material.contains(material.strip()))
    if reservation_number:
        bare = reservation_number.strip().lstrip("0")
        query = query.where(or_(R.reservation_number == reservation_number.strip(), R.reservation_number == bare))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    ordered = query.order_by(
        func.coalesce(R.saving_value, 0).desc(), R.saving_qty.desc(), R.raised_on.desc(), R.reservation_number.desc(),
        R.reservation_item,
    )
    return list(db.scalars(ordered.limit(limit).offset(offset))), total


def lookup(db: Session, keys: list[tuple[str, str]]) -> list[VerdictPreviewRow]:
    """The rows for these reservation items (a ledger page's), where there are any."""
    if not keys:
        return []
    R = VerdictPreviewRow
    numbers = {n for n, _ in keys}
    wanted = set(keys)
    found = db.scalars(select(R).where(R.reservation_number.in_(numbers)))
    return [r for r in found if (r.reservation_number, r.reservation_item) in wanted]
