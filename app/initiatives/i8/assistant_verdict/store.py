"""The ``i8_assistant_verdict`` table: written by :mod:`.runner`, read by the
register.

Every read here is by key or one small filter. The register asks for the
verdicts of the lines on the page it is serving and nothing else -- it never
scans the table, and it never touches EBAN or MSEG for this.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.models.i8_assistant_verdict import (
    STATUS_AWAITING_PRICE,
    STATUS_JUDGED,
    AssistantVerdictRecord as R,
)

Key = tuple[str, str]

#: Keys per read: two parameters each, and SQL Server takes at most 2,100.
_CHUNK = 200


@dataclass(frozen=True)
class StoredVerdict:
    """One row, in the shape the API maps from. Deliberately not the ORM
    object: the register holds these in its snapshot, and a detached ORM
    instance there is a lazy-load waiting to happen."""

    requisition: str
    requisition_item: str
    status: str
    outcome: str | None
    reason: str | None
    rule_codes: tuple[str, ...]
    findings: tuple[dict, ...]
    session_id: str | None
    capture_kind: str
    price_checked: bool
    stock_on_day: Decimal | None
    reorder_point: Decimal | None
    open_po_on_day: Decimal | None
    open_po_lines: int
    line_value: Decimal | None
    new_price: Decimal | None

    @property
    def key(self) -> Key:
        return (self.requisition, self.requisition_item)


def _of(row: R) -> StoredVerdict:
    return StoredVerdict(
        requisition=row.requisition,
        requisition_item=row.requisition_item,
        status=row.status,
        outcome=row.outcome,
        reason=row.reason,
        rule_codes=tuple(c for c in (row.rule_codes or "").split("|") if c),
        findings=tuple(json.loads(row.findings_json)) if row.findings_json else (),
        session_id=row.session_id,
        capture_kind=row.capture_kind,
        price_checked=row.price_checked,
        stock_on_day=row.stock_on_day,
        reorder_point=row.reorder_point,
        open_po_on_day=row.open_po_on_day,
        open_po_lines=row.open_po_lines,
        line_value=row.line_value,
        new_price=row.new_price,
    )


def _any_of(chunk: Sequence[Key]):
    """``(requisition = a AND item = b) OR ...``: SQL Server has no row-value IN."""
    return or_(*(and_(R.requisition == n, R.requisition_item == i) for n, i in chunk))


def captured_keys(db: Session) -> dict[Key, str]:
    """Every stored key with the rule version it was judged with, so the runner
    can tell a line it has never seen from one the rules have moved past."""
    return {
        (n, i): (v or "")
        for n, i, v in db.execute(
            select(R.requisition, R.requisition_item, R.rule_version)
        )
    }


def read(db: Session, keys: Iterable[Key]) -> dict[Key, StoredVerdict]:
    """The stored verdicts for these lines, by key."""
    wanted = list(dict.fromkeys(keys))
    out: dict[Key, StoredVerdict] = {}
    for start in range(0, len(wanted), _CHUNK):
        chunk = wanted[start : start + _CHUNK]
        if not chunk:
            continue
        for row in db.scalars(select(R).where(_any_of(chunk))):
            out[(row.requisition, row.requisition_item)] = _of(row)
    return out


def awaiting_price(db: Session, limit: int) -> list[R]:
    """Captured lines still waiting for a purchase order to bring a price,
    oldest first -- the ones that have waited longest get judged first."""
    return list(
        db.scalars(
            select(R)
            .where(R.status == STATUS_AWAITING_PRICE)
            .order_by(R.raised_on, R.requisition, R.requisition_item)
            .limit(limit)
        )
    )


def capture(db: Session, rows: Sequence[dict]) -> int:
    """Write the shelf for lines never seen before. Returns the number added.

    No update path on purpose: a captured row is a record of a moment, and the
    moment does not happen twice. :func:`judge` fills the verdict in later.
    """
    if not rows:
        return 0
    db.add_all([R(**row) for row in rows])
    db.flush()
    return len(rows)


def judge(db: Session, row: R, verdict, *, price_checked: bool, rule_version: str) -> None:
    """Record the verdict on a row already captured."""
    row.status = STATUS_JUDGED
    row.judged_at = datetime.now(timezone.utc)
    row.outcome = verdict.outcome
    row.reason = verdict.reason[:400] if verdict.reason else None
    row.rule_codes = "|".join(verdict.codes) or None
    row.findings_json = (
        json.dumps(
            [
                {
                    "code": f.code,
                    "headline": f.headline,
                    "detail": f.detail,
                    "evidence": list(f.evidence),
                }
                for f in verdict.findings
            ]
        )
        if verdict.findings
        else None
    )
    row.price_checked = price_checked
    row.rule_version = rule_version


def forget(db: Session, rule_version: str) -> int:
    """Send every row judged with a superseded rule back to the queue.

    Not a delete: the captured shelf is still a record of that day and must
    survive a rule change. Only the verdict over it is cleared.
    """
    rows = list(db.scalars(select(R).where(R.status == STATUS_JUDGED, R.rule_version != rule_version)))
    for row in rows:
        row.status = STATUS_AWAITING_PRICE
        row.judged_at = None
        row.outcome = None
        row.reason = None
        row.rule_codes = None
        row.findings_json = None
    db.flush()
    return len(rows)
