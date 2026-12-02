"""The ``i13_non_ai_suggestion`` table: written by :mod:`.runner`, read by the
Utilization Ledger and its card. Every read here is by key or one aggregate --
the screens never touch RESB for this."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import Session

from app.initiatives.i13.non_ai_suggestion.compute import (
    AI_HIGHER,
    AI_LOWER,
    GUIDE_ONLY,
    NO_SUGGESTION,
    NOT_ENOUGH_HISTORY,
    SAME,
    Sized,
)
from app.models.i13_non_ai_suggestion import BASIS_BDTER, NonAiSuggestionRecord as R

Key = tuple[str, str]

#: Keys per read: two parameters each, and SQL Server takes at most 2,100.
_CHUNK = 200


def versions(db: Session) -> dict[Key, str]:
    """Every stored key with the rule version it was sized with."""
    return {(r[0], r[1]): r[2] for r in db.execute(select(R.reservation_number, R.reservation_item, R.rule_version))}


def _any_of(chunk: list[Key]):
    """``(number = a AND item = b) OR ...``: SQL Server has no row-value IN."""
    return or_(*(and_(R.reservation_number == n, R.reservation_item == i) for n, i in chunk))


def save(db: Session, rows: Iterable[Sized]) -> int:
    """Insert ``rows``, replacing any stored row for the same key. The caller commits."""
    rows = list(rows)
    keys = [(r["reservation_number"], r["reservation_item"]) for r in rows]
    for i in range(0, len(keys), _CHUNK):
        db.execute(delete(R).where(_any_of(keys[i : i + _CHUNK])))
    db.add_all(R(**r.values) for r in rows)
    db.flush()
    return len(rows)


def by_keys(db: Session, keys: Iterable[Key]) -> dict[Key, R]:
    """The stored rows for these keys -- one page of the ledger at a time."""
    wanted = sorted(set(keys))
    out: dict[Key, R] = {}
    for i in range(0, len(wanted), _CHUNK):
        for row in db.execute(select(R).where(_any_of(wanted[i : i + _CHUNK]))).scalars():
            out[(row.reservation_number, row.reservation_item)] = row
    return out


def one(db: Session, key: Key) -> R | None:
    return db.execute(
        select(R).where(R.reservation_number == key[0], R.reservation_item == key[1])
    ).scalar_one_or_none()


def keys(db: Session, *, outcome: str | None = None, material: str | None = None, plant: str | None = None) -> set[Key]:
    """The stored keys, optionally of one outcome -- the ledger's "AI on the day" filter."""
    stmt = select(R.reservation_number, R.reservation_item)
    if outcome:
        stmt = stmt.where(R.outcome == outcome)
    if material:
        stmt = stmt.where(R.material == material)
    if plant:
        stmt = stmt.where(R.plant == plant)
    return {(r[0], r[1]) for r in db.execute(stmt)}


@dataclass(frozen=True)
class Totals:
    lines: int
    ai_lower: int
    same: int
    ai_higher: int
    guide_only: int
    not_enough_history: int
    no_suggestion: int
    saving_quantity: Decimal
    saving_value: Decimal
    lines_without_price: int
    """AI lower, but no price: their units count, their value does not."""
    lines_dated_by_requirement: int
    """No RESB-CRDAT: sized on the requirement date instead."""
    first_day: date | None
    last_day: date | None
    last_computed_at: datetime | None


def totals(db: Session, *, material: str | None = None, plant: str | None = None) -> Totals:
    """The card: how many were sized, how each came out, and the possible saving."""
    filters = []
    if material:
        filters.append(R.material == material)
    if plant:
        filters.append(R.plant == plant)
    by_outcome = dict(
        db.execute(select(R.outcome, func.count()).where(*filters).group_by(R.outcome)).all()
    )
    agg = db.execute(
        select(
            func.count(),
            func.sum(R.saving_quantity),
            func.sum(R.saving_value),
            func.min(R.created_on),
            func.max(R.created_on),
            func.max(R.computed_at),
        ).where(*filters)
    ).one()
    unpriced = db.execute(
        select(func.count()).where(*filters, R.outcome == AI_LOWER, R.counts_saving, R.saving_value.is_(None))
    ).scalar_one()
    by_requirement = db.execute(
        select(func.count()).where(*filters, R.created_on_basis == BASIS_BDTER)
    ).scalar_one()
    return Totals(
        lines=agg[0] or 0,
        ai_lower=by_outcome.get(AI_LOWER, 0),
        same=by_outcome.get(SAME, 0),
        ai_higher=by_outcome.get(AI_HIGHER, 0),
        guide_only=by_outcome.get(GUIDE_ONLY, 0),
        not_enough_history=by_outcome.get(NOT_ENOUGH_HISTORY, 0),
        no_suggestion=by_outcome.get(NO_SUGGESTION, 0),
        saving_quantity=Decimal(agg[1] or 0),
        saving_value=Decimal(agg[2] or 0),
        lines_without_price=unpriced or 0,
        lines_dated_by_requirement=by_requirement or 0,
        first_day=agg[3],
        last_day=agg[4],
        last_computed_at=agg[5],
    )
