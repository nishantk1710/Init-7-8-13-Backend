"""Capture the shelf when a line appears, and judge it once there is a price.

Two phases, because the two facts arrive at different times.

**Capture.** A requisition line raised on or after the cutover and never seen
before: read what the plant held and what was already on order, and write it
down. The OData delta re-reads stock for every material whose movements moved,
so this runs within the hour of the line being raised and the figures are the
live ones. A row written this way is ``Captured``.

Lines raised between the cutover and the day this first runs are rebuilt
instead -- today's figures less the movements since, a window of days rather
than years -- and marked ``Rebuilt`` so nobody reads an inference as a record.
The distinction is not a judgement call: a row is ``Captured`` exactly when no
movement had to be taken back off, which is the honest test.

**Judge.** A new purchase is judged the moment it is captured -- none of its
rules needs a price. A repair waits, because
:data:`~.rules.DEARER_THAN_NEW` compares against what the repair was ordered
at and that lives on the purchase order. It is judged when the order arrives,
or after ``I8_ASSISTANT_VERDICT_PRICE_WAIT_DAYS`` without one, and the row then
records that the price check never ran rather than implying it passed.

Both phases are bounded by ``I8_ASSISTANT_VERDICT_BATCH`` so one run stays
short; the rest follow on the next.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from app.initiatives.i8.assistant_verdict import store
from app.initiatives.i8.assistant_verdict.preview import build_facts
from app.initiatives.i8.assistant_verdict.rules import (
    EvidenceTable,
    Finding,
    LineFacts,
    RULE_CODES,
    judge as judge_facts,
)
from app.initiatives.i8.assistant_verdict.sources import load_inputs
from app.initiatives.i8.config import I8Settings, get_i8_settings
from app.initiatives.i8.register import NEW_PURCHASE, REPAIR
from app.models.i8_assistant_verdict import (
    BASIS_BADAT,
    CAPTURE_CAPTURED,
    CAPTURE_REBUILT,
    STATUS_AWAITING_PRICE,
    STATUS_JUDGED,
)

logger = logging.getLogger(__name__)

ZERO = Decimal("0")

#: Bumped whenever a rule or its inputs change, so stored verdicts are judged
#: again instead of quietly disagreeing with the code that produced them. The
#: rules as of 8-Dec-2026: the five in :data:`~.rules.RULE_CODES`, with supply
#: counted only while it is inside the date the vendor promised and stock only
#: against a maintained reorder point.
#:
#: 9-Dec-2026: no rule changed, but every finding now carries the documents it
#: was reached from, and the working under "already on order" was corrected --
#: it had gone on explaining the looser open-order figure after the rule moved
#: to the dependable one. Bumped so the rows already judged are written again
#: WITH their working, rather than a line raised today showing its orders and
#: the line beside it showing a bare assertion.
RULE_DATE = "2026-12-09"


def rule_version() -> str:
    return f"verdict-{RULE_DATE}/{len(RULE_CODES)}"


@dataclass(frozen=True)
class RunTotals:
    captured: int = 0
    judged_at_capture: int = 0
    awaiting_price: int = 0
    judged_later: int = 0
    judged_without_price: int = 0
    requeued: int = 0

    def __str__(self) -> str:
        return (
            f"captured {self.captured}, judged at capture {self.judged_at_capture}, "
            f"awaiting price {self.awaiting_price}, judged later {self.judged_later} "
            f"({self.judged_without_price} without a price), requeued {self.requeued}"
        )


def _needs_a_price(facts: LineFacts) -> bool:
    """Only a repair does. Every new-purchase rule reads the shelf and the
    orders, neither of which waits for anything."""
    return facts.line_type == REPAIR


def _has_price(facts: LineFacts) -> bool:
    return facts.line_value is not None and facts.new_price is not None


def _capture_kind(facts: LineFacts, rewound: bool) -> str:
    """Which of the two the day's figures are.

    ``rewound`` is "a movement was posted on or after this line's day", so
    ``Captured`` means **nothing has moved since** and today's balance is
    still that day's -- not, as the name suggests, that somebody read it
    within the hour. Worth knowing before either word is shown to a reader:
    a repair whose own 541 posted the same day (2,701 of 2,985) always reads
    ``Rebuilt``, and a month-old line on a dormant part reads ``Captured``.
    """
    return CAPTURE_REBUILT if rewound else CAPTURE_CAPTURED


def _row(facts: LineFacts, *, rewound: bool) -> dict:
    requisition, item = facts.key.removeprefix("PR-").rsplit("-", 1)
    return {
        "requisition": requisition,
        "requisition_item": item,
        "material": facts.material,
        "plant": facts.plant,
        "line_type": facts.line_type,
        "raised_on": facts.day,
        "raised_on_basis": facts.day_basis,
        "quantity": facts.quantity,
        "session_id": facts.session_id,
        "capture_kind": _capture_kind(facts, rewound),
        "stock_on_day": facts.usable_stock_on_day,
        "stock_is_floor": facts.stock_is_floor,
        "stock_condition_unknown": facts.stock_condition_unknown,
        "stock_type_move_after": facts.stock_type_move_after,
        "reorder_point": facts.reorder_point,
        "open_po_on_day": facts.open_po_on_day,
        "open_po_lines": facts.open_po_lines,
        "open_po_all": facts.open_po_all,
        "po_dating_known": facts.po_dating_known,
        "line_value": facts.line_value,
        "new_price": facts.new_price,
    }


def _facts_from(row, cfg: I8Settings, inputs=None) -> LineFacts:
    """A stored row read back as rules input.

    ``peers`` is deliberately empty. The lines that were in flight beside this
    one are long settled by the time a price arrives, and looking at them now
    would judge the decision against a world that did not exist when it was
    taken. What the first sitting saw is carried forward instead.

    ``inputs`` is the opposite case and is passed where there is one. The
    DOCUMENTS behind a rule -- which orders, promised when -- are still the
    same documents, and a row whose verdict is being written again after a
    rule change would otherwise show a bare assertion where a line captured an
    hour ago shows its working. The figures stay the stored ones either way;
    only the working is rebuilt, and it says so when the two no longer agree.
    """
    part = (row.material, row.plant or "")
    return LineFacts(
        key=f"PR-{row.requisition}-{row.requisition_item}",
        line_type=row.line_type,
        material=row.material,
        plant=row.plant,
        day=row.raised_on,
        day_basis=row.raised_on_basis,
        quantity=row.quantity if row.quantity is not None else ZERO,
        session_id=row.session_id,
        usable_stock_on_day=row.stock_on_day,
        stock_is_floor=row.stock_is_floor,
        stock_condition_unknown=row.stock_condition_unknown,
        stock_type_move_after=row.stock_type_move_after,
        reorder_point=row.reorder_point,
        open_po_on_day=row.open_po_on_day if row.open_po_on_day is not None else ZERO,
        open_po_lines=row.open_po_lines,
        open_po_all=row.open_po_all if row.open_po_all is not None else ZERO,
        po_dating_known=row.po_dating_known,
        line_value=row.line_value,
        new_price=row.new_price,
        peers=(),
        po_lines=inputs.po_lines.get(part, []) if inputs else (),
        moves=inputs.moves.get(part, []) if inputs else (),
        stock_today=inputs.stock.get(part) if inputs else None,
    )


def _table_of(raw) -> EvidenceTable | None:
    """A stored working read back. Absent on every row written before
    9-Dec-2026, which simply have none to show."""
    if not raw:
        return None
    return EvidenceTable(
        columns=tuple(raw.get("columns", ())),
        rows=tuple(tuple(r) for r in raw.get("rows", ())),
        total=raw.get("total"),
        note=raw.get("note"),
    )


def _carried(row) -> tuple[Finding, ...]:
    """The findings the capture sitting recorded, read back."""
    if not row.findings_json:
        return ()
    return tuple(
        Finding(
            code=f["code"],
            headline=f["headline"],
            detail=f["detail"],
            evidence=tuple(f.get("evidence", ())),
            # Carried, not rebuilt. A repair is judged twice and the second
            # sitting holds no documents -- without this the working written
            # at capture would vanish the moment a price arrived.
            table=_table_of(f.get("table")),
        )
        for f in json.loads(row.findings_json)
    )


def capture_new_lines(
    db: Session,
    cfg: I8Settings | None = None,
    *,
    today: date | None = None,
    inputs=None,
) -> RunTotals:
    """Phase one: every line raised on or after the cutover we have not seen.

    ``inputs`` lets the caller hand over reads it has already paid for -- the
    five passes behind them take about two minutes, and both phases need the
    same ones.
    """
    cfg = cfg or get_i8_settings()
    today = today or date.today()

    known = store.captured_keys(db)
    inputs = load_inputs(db, cfg) if inputs is None else inputs
    facts = build_facts(inputs, cfg)

    captured = judged = waiting = 0
    for fact in sorted(facts, key=lambda f: (f.day or date.min, f.key)):
        if captured >= cfg.assistant_verdict_batch:
            break
        if fact.day is None or fact.day < cfg.assistant_verdict_cutover:
            continue
        requisition, item = fact.key.removeprefix("PR-").rsplit("-", 1)
        if (requisition, item) in known:
            continue

        part = (fact.material, fact.plant or "")
        rewound = any(m.posted >= fact.day for m in inputs.moves.get(part, []))
        row = _row(fact, rewound=rewound)

        verdict = judge_facts(fact)
        if _needs_a_price(fact) and not _has_price(fact):
            # Hold the peer findings; the price sitting carries them forward.
            row["status"] = STATUS_AWAITING_PRICE
            row["price_checked"] = False
            waiting += 1
        else:
            row["status"] = STATUS_JUDGED
            row["price_checked"] = True
            row["rule_version"] = rule_version()
            judged += 1
        row["outcome"] = verdict.outcome
        row["reason"] = (verdict.reason or "")[:400] or None
        row["rule_codes"] = "|".join(verdict.codes) or None
        row["findings_json"] = _as_json(verdict.findings)
        store.capture(db, [row])
        captured += 1

    return RunTotals(captured=captured, judged_at_capture=judged, awaiting_price=waiting)


def _as_json(findings) -> str | None:
    if not findings:
        return None
    return json.dumps(
        [
            {
                "code": f.code,
                "headline": f.headline,
                "detail": f.detail,
                "evidence": list(f.evidence),
                # The working, where the rule had documents to show. Written
                # out at the sitting that saw them: the orders and movements
                # behind a line cannot be re-read later without re-reading a
                # world that has moved, which is the whole reason this table
                # exists (9-Dec-2026).
                "table": (
                    {
                        "columns": list(f.table.columns),
                        "rows": [list(r) for r in f.table.rows],
                        "total": f.table.total,
                        "note": f.table.note,
                    }
                    if f.table
                    else None
                ),
            }
            for f in findings
        ]
    )


def judge_waiting(
    db: Session,
    cfg: I8Settings | None = None,
    *,
    today: date | None = None,
    inputs=None,
) -> RunTotals:
    """Phase two: repairs whose price has arrived, or whose wait has run out."""
    cfg = cfg or get_i8_settings()
    today = today or date.today()

    rows = store.awaiting_price(db, cfg.assistant_verdict_batch)
    if not rows:
        return RunTotals()

    inputs = load_inputs(db, cfg) if inputs is None else inputs
    prices = {
        ((r["banfn"] or "").strip(), (r["bnfpo"] or "").strip()): r for r in inputs.lines
    }

    judged = without = 0
    for row in rows:
        live = prices.get((row.requisition, row.requisition_item))
        line_value = _unit_price(live) if live else None
        new_price = inputs.new_price.get((row.material, row.plant or ""))

        has_price = line_value is not None and new_price is not None
        waited_out = (
            row.raised_on is not None
            and (today - row.raised_on).days >= cfg.assistant_verdict_price_wait_days
        )
        if not has_price and not waited_out:
            continue

        if has_price:
            row.line_value = line_value
            row.new_price = new_price

        facts = _facts_from(row, cfg, inputs)
        verdict = judge_facts(facts, carried=_carried(row))
        store.judge(db, row, verdict, price_checked=has_price, rule_version=rule_version())
        judged += 1
        if not has_price:
            without += 1

    db.flush()
    return RunTotals(judged_later=judged, judged_without_price=without)


def _unit_price(row) -> Decimal | None:
    netpr, peinh = row["netpr"], row["peinh"]
    if netpr is None or peinh is None:
        return None
    netpr, peinh = Decimal(str(netpr)), Decimal(str(peinh))
    return None if peinh <= 0 else netpr / peinh


def run(db: Session, cfg: I8Settings | None = None, *, today: date | None = None) -> RunTotals:
    """One cycle: requeue anything the rules have moved past, capture, judge.

    Safe to call after every delta. The reads behind a capture are expensive --
    the whole 80-series, five times, about two minutes -- so the cycle asks a
    one-count question first and returns without doing any of it when there is
    nothing waiting, which is the usual answer.
    """
    cfg = cfg or get_i8_settings()
    if not cfg.assistant_verdict_enabled:
        logger.info("i8 assistant verdict: off (I8_ASSISTANT_VERDICT_ENABLED)")
        return RunTotals()

    today = today or date.today()
    requeued = store.forget(db, rule_version())
    deadline = today - timedelta(days=cfg.assistant_verdict_price_wait_days)
    uncaptured, actionable = store.pending(db, cfg.assistant_verdict_cutover, deadline=deadline)
    if not uncaptured and not actionable and not requeued:
        logger.debug("i8 assistant verdict: nothing waiting")
        return RunTotals()
    logger.info(
        "i8 assistant verdict: %d line(s) to capture, %d ready to judge",
        uncaptured, actionable,
    )

    # Read once, use twice. Both phases want the same five passes and they
    # cost about two minutes together.
    inputs = load_inputs(db, cfg)
    first = capture_new_lines(db, cfg, today=today, inputs=inputs)
    second = judge_waiting(db, cfg, today=today, inputs=inputs)
    db.commit()

    totals = RunTotals(
        captured=first.captured,
        judged_at_capture=first.judged_at_capture,
        awaiting_price=first.awaiting_price,
        judged_later=second.judged_later,
        judged_without_price=second.judged_without_price,
        requeued=requeued,
    )
    logger.info("i8 assistant verdict: %s", totals)
    return totals
