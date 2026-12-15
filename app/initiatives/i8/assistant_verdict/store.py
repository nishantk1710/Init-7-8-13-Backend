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
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import and_, func, or_, select, text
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

    # The rest of the day's record. Stored since 8-Dec-2026 and served since
    # 9-Dec: the figures a verdict rests on were being kept and never shown,
    # so the card could say "we disagree" and not say what it had looked at.
    quantity: Decimal | None
    """What was asked for. Needed to turn a unit price into what the decision
    would have avoided."""
    raised_on: date | None
    raised_on_basis: str
    stock_is_floor: bool
    stock_condition_unknown: bool
    open_po_all: Decimal | None
    po_dating_known: bool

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
        quantity=row.quantity,
        raised_on=row.raised_on,
        raised_on_basis=row.raised_on_basis,
        stock_is_floor=row.stock_is_floor,
        stock_condition_unknown=row.stock_condition_unknown,
        open_po_all=row.open_po_all,
        po_dating_known=row.po_dating_known,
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


def of_record(row: R) -> StoredVerdict:
    """One stored row in the shape the API maps from.

    Public for the register import, which rebuilds rows from a file and has
    to hand the register exactly what this environment's own table would:
    findings parsed, rule codes split, and no ORM instance left where the
    register would later lazy-load from a closed session. Reaching for a
    private helper there would have been the same call with no promise
    attached to it.
    """
    return _of(row)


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


def read_all(db: Session) -> dict[Key, StoredVerdict]:
    """Every stored verdict, by key, in one query.

    For the register's Verdict filter, which has to know what EVERY matching
    row's column says before it cuts the page -- a filter applied to the page
    alone would narrow 25 rows and call the other 12,000 filtered out.
    :func:`read` asks by key, 200 keys to a query, so asking it the same
    question would be sixty round trips to answer one dropdown.

    Safe to read whole because of the cutover: only lines raised on or after
    ``assistant_verdict_cutover`` ever get a row, so this table is a few days
    of requisitions, not a row per register line. It grows with the days, not
    with the register.
    """
    return {
        (row.requisition, row.requisition_item): _of(row) for row in db.scalars(select(R))
    }


#: Requisition lines on or after the cutover that carry no verdict row yet.
#:
#: A cheap gate in front of an expensive run. :func:`.sources.load_inputs`
#: reads the whole 80-series five times over and takes about two minutes; once
#: an hour, for ever, mostly to find nothing, is not a reasonable thing to do
#: to the database. This answers "is there anything at all to do" from one
#: indexed count.
#:
#: Deliberately a SUPERSET. The day a line is judged on is its reservation's
#: creation date where it has one and its requisition date otherwise, and this
#: tests only the requisition date -- which is the later of the two, so no line
#: that has work pending is missed. It can say yes when the answer turns out to
#: be no, which costs one wasted run and never a missed line.
_PENDING_SQL = """
select count(*)
from v_eban b
left join i8_assistant_verdict v
       on v.requisition = b.banfn and v.requisition_item = b.bnfpo
where b.matnr like '80%'
  and coalesce(b.loekz, '') = ''
  and b.badat >= :cutover
  and v.id is null
"""


#: Rows waiting for a price that something can now be DONE about: either the
#: purchase order has arrived and brought one, or the wait has run out.
#:
#: Counting every waiting row instead was the first version, and it was wrong
#: in a way only a timed run showed: 24 repairs on the local copy have no
#: purchase order and never will, so the gate opened every hour and paid four
#: and a half minutes to judge nothing. A gate that is always open is not a
#: gate.
_ACTIONABLE_SQL = """
select count(*)
from i8_assistant_verdict v
left join v_ekpo p
       on p.banfn = v.requisition and p.bnfpo = v.requisition_item
where v.status = :awaiting
  and (p.netpr is not null or v.raised_on <= :deadline)
"""


def pending(db: Session, cutover, *, deadline) -> tuple[int, int]:
    """``(lines never captured, waiting rows worth judging now)``. Both cheap.

    ``deadline`` is the day a repair stops waiting for a price it is never
    going to get: today less ``I8_ASSISTANT_VERDICT_PRICE_WAIT_DAYS``.
    """
    uncaptured = db.execute(text(_PENDING_SQL), {"cutover": cutover}).scalar() or 0
    actionable = db.execute(
        text(_ACTIONABLE_SQL), {"awaiting": STATUS_AWAITING_PRICE, "deadline": deadline}
    ).scalar() or 0
    return int(uncaptured), int(actionable)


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


def findings_json(findings) -> str | None:
    """Findings as they are stored. **The only place this shape is written.**

    There were two copies until 9-Dec-2026 -- one here, one in the runner --
    and when findings gained their ``table`` of documents that morning only
    the runner's was changed. Every row written through this path silently
    lost its working, which is exactly the half-applied change the table was
    added to prevent. One function now, called by both.
    """
    if not findings:
        return None
    return json.dumps(
        [
            {
                "code": f.code,
                "headline": f.headline,
                "detail": f.detail,
                "evidence": list(f.evidence),
                "table": (
                    {
                        "columns": list(f.table.columns),
                        "rows": [list(r) for r in f.table.rows],
                        "total": f.table.total,
                        "note": f.table.note,
                    }
                    if getattr(f, "table", None)
                    else None
                ),
            }
            for f in findings
        ]
    )


def judge(db: Session, row: R, verdict, *, price_checked: bool, rule_version: str) -> None:
    """Record the verdict on a row already captured."""
    row.status = STATUS_JUDGED
    row.judged_at = datetime.now(timezone.utc)
    row.outcome = verdict.outcome
    row.reason = verdict.reason[:400] if verdict.reason else None
    row.rule_codes = "|".join(verdict.codes) or None
    row.findings_json = findings_json(verdict.findings)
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
