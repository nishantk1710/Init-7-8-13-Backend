"""What the assistant would have said on the day, and whether we stand behind
the decision that was taken instead. Pure: every input is handed in.

The register already lists every 80-series requisition line. This asks a
different question of each one -- not "is something odd about this part" but
"was THIS decision, on the day it was taken, one we would have argued with".
The difference matters on screen: :mod:`app.initiatives.i8.signals` flags a
material at a plant, so one part with fifty lines marks all fifty. A judgement
here is about one line and one day.

Why the outcomes are worded the way they are
--------------------------------------------
Four states, and three of them decline to criticise anybody:

* ``VIA_ASSISTANT`` -- they used it. Nothing to second-guess.
* ``NO_CONCERN`` -- we looked and found nothing against it.
* ``QUESTIONED`` -- a named rule fired, with its working.
* ``CANNOT_TELL`` -- there is not enough in SAP to have an opinion.

``QUESTIONED`` is deliberately not "we disagree". We see SAP. The requester saw
the part. I13's equivalent reaches the same conclusion from the other
direction: of its six outcomes, three (``Guide only``, ``Not enough history``,
``No suggestion``) exist only to avoid claiming a verdict it has not earned.

What must NOT become a rule
---------------------------
The same three traps :mod:`app.initiatives.i8.signals` documents, for the same
reasons, and they cost more here because this names a decision rather than a
part:

**Stock on the shelf during a repair is not a finding.** That IS the rotable
cycle -- swap in the good unit, send the failed one out. No repair rule below
reads stock.

**Several repairs open at once is not a finding.** Normal where a site runs
identical units. It counts only together with nobody ordering them, which is
:data:`STACKED_UNORDERED`.

**Stock is never a reason to criticise a purchase unless it stayed above the
reorder point.** Buying to keep MARC-MINBE covered is the buyer doing their
job. :data:`STOCK_COVERED` fires only when the shelf could have met the request
AND still held the reorder point afterwards -- and never at all where SAP has
no reorder point to hold, which is most of the series: 295 of 3,256 80-series
MARC rows maintain one, all of them on a reorder-point MRP type. On the other
2,961 the part is planned by MRP against forecast demand, and a stock balance
is no basis for second-guessing that.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Sequence

from app.initiatives.i8.register import NEW_PURCHASE, REPAIR

ZERO = Decimal("0")

# --- outcomes --------------------------------------------------------------

VIA_ASSISTANT = "VIA_ASSISTANT"
NO_CONCERN = "NO_CONCERN"
QUESTIONED = "QUESTIONED"
CANNOT_TELL = "CANNOT_TELL"

OUTCOMES = (VIA_ASSISTANT, NO_CONCERN, QUESTIONED, CANNOT_TELL)

# --- rules -----------------------------------------------------------------

#: Bought new while the shelf could have met it and still held the reorder
#: point. New purchases only.
STOCK_COVERED = "STOCK_COVERED"

#: Bought new while enough was already on order and not yet delivered. New
#: purchases only.
SUPPLY_ON_ORDER = "SUPPLY_ON_ORDER"

#: Bought new while a repair of the same part was out and still INSIDE its
#: promised date. Past the promised date, buying is usually the right call --
#: see the signals module: of 44 open repair PO lines, 21 were overdue and 19
#: had no promised date at all.
REPAIR_DUE_BACK = "REPAIR_DUE_BACK"

#: Sent for repair at more than a new one costs. Repairs only.
DEARER_THAN_NEW = "DEARER_THAN_NEW"

#: Raised a repair while others for the same part were already waiting with no
#: purchase order. Duplication AND backlog, never duplication alone.
STACKED_UNORDERED = "STACKED_UNORDERED"

RULE_CODES: tuple[str, ...] = (
    STOCK_COVERED,
    SUPPLY_ON_ORDER,
    REPAIR_DUE_BACK,
    DEARER_THAN_NEW,
    STACKED_UNORDERED,
)

#: How many waiting requests it takes before a backlog is worth naming. Two,
#: matching :data:`app.initiatives.i8.signals.BACKLOG_MINIMUM`: one waiting is a
#: queue, two for one part is a queue nobody is working.
BACKLOG_MINIMUM = 2


@dataclass(frozen=True)
class PeerLine:
    """Another requisition line for the same material and plant.

    ``received_on`` is how a past day is answered at all. SAP does not record
    WHEN a line was closed, only that it is closed now, so "was this open back
    then" is unanswerable from the flag. The first goods receipt is: a line
    still open now was certainly open then, and a line closed now was open
    until it was received.
    """

    key: str
    line_type: str
    raised_on: date | None
    ordered_on: date | None
    due_date: date | None
    received_on: date | None
    quantity: Decimal

    def open_on(self, day: date) -> bool:
        if self.raised_on is None or self.raised_on >= day:
            return False
        return self.received_on is None or self.received_on >= day

    def unordered_on(self, day: date) -> bool:
        return self.open_on(day) and (self.ordered_on is None or self.ordered_on >= day)


@dataclass(frozen=True)
class LineFacts:
    """One register line and the world as it stood the morning it was raised."""

    key: str
    line_type: str
    material: str
    plant: str | None
    day: date | None
    day_basis: str
    """``RESB_CRDAT`` where the repair order dated it, else ``EBAN_BADAT``."""

    quantity: Decimal
    session_id: str | None

    usable_stock_on_day: Decimal | None
    stock_is_floor: bool
    """The rewind ran out of movements and returned zero. Not a measurement."""
    stock_condition_unknown: bool
    """The shelf holds damaged units today and MSEG carries no valuation type,
    so how many of the rebuilt units were serviceable cannot be known. A
    separate state from :attr:`stock_is_floor`: that one is the extract ending,
    this one is a limit of what SAP records at all."""
    stock_type_move_after: bool
    reorder_point: Decimal | None

    open_po_on_day: Decimal
    """Supply that could be RELIED ON that day: ordered, undelivered, and still
    inside its promised date. Not the same as everything left open -- see
    :func:`.asof.dependable_po_as_of`."""
    open_po_lines: int
    open_po_all: Decimal
    """Everything still open that day, late or undated included. Reported so
    the gap between the two is visible; no rule reads it."""
    po_dating_known: bool
    """False when no PO line of this part could be dated, so open supply is
    unknown rather than nil."""

    line_value: Decimal | None
    """Unit net price on this line, where it has a PO."""
    new_price: Decimal | None
    """MBEW moving average at this plant. None includes the R1.00 placeholder."""

    peers: Sequence[PeerLine] = ()


@dataclass(frozen=True)
class Finding:
    code: str
    headline: str
    detail: str
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class Judgement:
    outcome: str
    findings: tuple[Finding, ...]
    reason: str
    """Why the outcome is what it is, in one line -- carries the CANNOT_TELL
    cause, which is the thing a reader will ask about first."""

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(f.code for f in self.findings)


def _n(value: Decimal | None) -> str:
    return "unknown" if value is None else f"{value:,.0f}"


def _new_purchase_findings(facts: LineFacts) -> list[Finding]:
    found: list[Finding] = []
    day = facts.day
    assert day is not None

    # --- it was already on the shelf -------------------------------------
    #
    # Guarded twice. Without a reorder point we say nothing at all: buying to
    # hold a level we cannot see is not something to criticise. And the shelf
    # has to cover the request AND still hold that level afterwards.
    stock = facts.usable_stock_on_day
    floor = facts.reorder_point
    if (
        stock is not None
        and not facts.stock_is_floor
        and not facts.stock_condition_unknown
        and floor is not None
    ):
        remaining = stock - facts.quantity
        if facts.quantity > 0 and remaining >= floor:
            found.append(
                Finding(
                    code=STOCK_COVERED,
                    headline="There were enough on the shelf that day",
                    detail=(
                        f"{_n(stock)} usable on hand when this was raised, against "
                        f"{_n(facts.quantity)} asked for. Issuing them would have left "
                        f"{_n(remaining)}, still at or above the reorder point of "
                        f"{_n(floor)}. The assistant would have shown the stock before "
                        "the request was raised."
                    ),
                    evidence=(
                        f"Rebuilt from today's stock less every movement posted on or after {day}",
                        f"Reorder point MARC-MINBE at this plant -- {_n(floor)}",
                    ),
                )
            )

    # --- it was already on order -----------------------------------------
    if facts.po_dating_known and facts.quantity > 0 and facts.open_po_on_day >= facts.quantity:
        found.append(
            Finding(
                code=SUPPLY_ON_ORDER,
                headline="Enough was already on order that day",
                detail=(
                    f"{_n(facts.open_po_on_day)} already ordered, not yet delivered and "
                    f"still inside the date the vendor promised, across "
                    f"{facts.open_po_lines} line(s) when this was raised -- against "
                    f"{_n(facts.quantity)} asked for. The assistant would have shown the "
                    "open order rather than starting a second one."
                ),
                evidence=(
                    f"Open purchase-order quantity rebuilt as at {day}",
                    f"{facts.open_po_lines} line(s) created before that day, not yet "
                    "received, and not yet late",
                ),
            )
        )

    # --- a repair was coming back, and was not late ----------------------
    for peer in facts.peers:
        if peer.line_type != REPAIR or not peer.open_on(day):
            continue
        if peer.due_date is None or peer.due_date < day:
            continue  # late, or never promised: buying was probably right
        found.append(
            Finding(
                code=REPAIR_DUE_BACK,
                headline="A repair of this part was due back",
                detail=(
                    f"A repair raised {peer.raised_on} was promised for {peer.due_date}, "
                    f"{(peer.due_date - day).days} days after this was raised, and was "
                    "not yet late. The assistant would have shown the repair and asked "
                    "whether it covered the need."
                ),
                evidence=(
                    f"{peer.key} -- raised {peer.raised_on}, promised {peer.due_date}",
                    f"Still open on {day}",
                ),
            )
        )
        break

    return found


def _repair_findings(facts: LineFacts) -> list[Finding]:
    found: list[Finding] = []
    day = facts.day
    assert day is not None

    # --- dearer than replacing it ----------------------------------------
    #
    # Only against a real price. MBEW carries R1.00 on parts nobody has priced,
    # and comparing to that flags every repair ever ordered.
    if (
        facts.new_price is not None
        and facts.new_price > 0
        and facts.line_value is not None
        and facts.line_value > facts.new_price
    ):
        over = (facts.line_value / facts.new_price * 100).quantize(Decimal("1"))
        found.append(
            Finding(
                code=DEARER_THAN_NEW,
                headline="The repair cost more than a new one",
                detail=(
                    f"Ordered at {facts.line_value:,.2f} against a new price of "
                    f"{facts.new_price:,.2f} -- {over}% of replacing it outright. The "
                    "assistant would have shown the new price beside the repair."
                ),
                evidence=(
                    f"Unit net price on this line -- {facts.line_value:,.2f}",
                    f"MBEW moving average at this plant -- {facts.new_price:,.2f}",
                ),
            )
        )

    # --- piling repairs onto a queue nobody is working --------------------
    waiting = [p for p in facts.peers if p.line_type == REPAIR and p.unordered_on(day)]
    if len(waiting) >= BACKLOG_MINIMUM:
        oldest = min((p for p in waiting if p.raised_on), key=lambda p: p.raised_on, default=None)
        found.append(
            Finding(
                code=STACKED_UNORDERED,
                headline=f"{len(waiting)} repairs of this part were already waiting unordered",
                detail=(
                    (
                        f"The oldest had been waiting {(day - oldest.raised_on).days} days "
                        if oldest and oldest.raised_on
                        else "None of them had a purchase order "
                    )
                    + "when this one was raised. Several repairs of one part is ordinary "
                    "where a site runs identical units; several nobody has ordered is not."
                ),
                evidence=tuple(
                    f"{p.key} -- raised {p.raised_on or 'date not recorded'}, not ordered"
                    for p in waiting[:5]
                ),
            )
        )

    return found


def judge(facts: LineFacts, *, carried: Sequence[Finding] = ()) -> Judgement:
    """The outcome for one line, with every rule that fired and its working.

    ``carried`` are findings raised in an EARLIER sitting and handed back in.
    A repair is judged twice: once when it is raised, against the shelf and the
    other lines in flight, and again when its purchase order finally brings a
    price. The second sitting has no peers to look at -- they are long past --
    so what the first found travels forward rather than being re-derived from
    a world that has moved on.
    """
    if facts.session_id:
        return Judgement(VIA_ASSISTANT, (), "Raised through the reservation assistant")

    if facts.day is None:
        return Judgement(
            CANNOT_TELL, (), "No date on the request, so there is no day to judge it on"
        )

    fresh = (
        _repair_findings(facts) if facts.line_type == REPAIR else _new_purchase_findings(facts)
    )
    # Carried first: they are the older observation, and a reader works down
    # the page in the order things were noticed. De-duplicated by rule, because
    # re-running a rule that already fired must not say it twice.
    seen = {f.code for f in carried}
    findings = list(carried) + [f for f in fresh if f.code not in seen]
    if findings:
        return Judgement(QUESTIONED, tuple(findings), findings[0].headline)

    # Nothing fired on a new purchase. That means something only if we could
    # actually see the shelf and the open orders on the day.
    #
    # A MISSING REORDER POINT IS NOT A BLIND SPOT. It means the part is not
    # planned to one, so the stock rule does not apply -- the other two still
    # ran, and the line has been checked. Treating it as "cannot tell" would
    # put that answer on nine lines in ten and make the column worthless.
    if facts.line_type == NEW_PURCHASE:
        blind: list[str] = []
        if facts.stock_is_floor:
            blind.append("the movement history does not reach back to that day")
        elif facts.stock_condition_unknown:
            blind.append("damaged units on the shelf cannot be told apart that far back")
        elif facts.usable_stock_on_day is None:
            blind.append("SAP holds no stock record for this part at this plant")
        if not facts.po_dating_known:
            blind.append("no purchase-order line of this part could be dated")
        if blind:
            return Judgement(CANNOT_TELL, (), "Not enough to judge it: " + ", ".join(blind))

    return Judgement(NO_CONCERN, (), "Nothing on the day argues against it")
