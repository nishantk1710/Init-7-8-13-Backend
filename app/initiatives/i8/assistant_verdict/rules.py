"""What the assistant would have said on the day, and whether we stand behind
the decision that was taken instead. Pure: every input is handed in.

The register already lists every 80-series requisition line. This asks a
different question of each one -- not "is something odd about this part" but
"was THIS decision, on the day it was taken, one we would have argued with".

Until 9-Dec-2026 a second feature answered the first question: ``signals``,
which flagged a material at a plant, so one part with fifty lines marked all
fifty. It was removed on the TL's ruling -- its three rules all restated
something a rule here already says about the line itself, and two cards making
near-identical statements on one page taught readers to skim both. What it
knew is kept below, because the traps it documented are still traps.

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
Three traps, measured on the 19-Nov-2026 production analysis. They cost more
here than they did in the feature that first documented them, because this
names a decision rather than a part:

**Stock on the shelf during a repair is not a finding.** That IS the rotable
cycle -- swap in the good unit, send the failed one out. No repair rule below
reads stock.

**Several repairs open at once is not a finding.** Normal where a site runs
identical units. A rule for it existed until 9-Dec-2026 and fired only when
nobody had ordered any of them; it went with the other two the TL cut.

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

from app.initiatives.i8.assistant_verdict import asof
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

#: Sent for repair at more than a new one costs. Repairs only.
DEARER_THAN_NEW = "DEARER_THAN_NEW"

#: Two rules since 9-Dec-2026, down from five. Ruled by the TL: only these two
#: question a line, because only these two name a cost somebody could actually
#: have avoided, and a number nobody can put a figure on is an argument rather
#: than a finding.
#:
#: The three that went -- enough already on order, a repair due back, and
#: repairs piling up unordered -- now produce NO FINDING AT ALL rather than a
#: quieter one. A "No concern" verdict with warning cards underneath is the
#: same mixed message the register's signals were removed for on the same day.
RULE_CODES: tuple[str, ...] = (
    STOCK_COVERED,
    DEARER_THAN_NEW,
)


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

    po_lines: Sequence[asof.PoLine] = ()
    """Every purchase-order line of this part, for the working under the
    "already on order" rule. Empty at the price sitting, which has no document
    to re-read and carries the first sitting's working forward instead."""
    moves: Sequence[asof.StockMove] = ()
    """Every stock movement of this part, for the working under the stock
    rule: what came back off today's balance to reach the day's figure."""
    stock_today: Decimal | None = None
    """The balance the rewind started from. Without it the arithmetic under
    the stock rule cannot be shown, only asserted."""


#: Rows shown before the rest are folded into a note. A part can carry dozens
#: of purchase-order lines and the point of the working is to be read, not to
#: be complete at any length.
MAX_WORKING_ROWS = 8


@dataclass(frozen=True)
class EvidenceTable:
    """The documents a finding was reached from, as a table a reader can take
    into SAP and check row by row.

    Added 9-Dec-2026, on the TL's ruling: the findings asserted figures --
    "14 already ordered, across 2 line(s)" -- and gave nobody a way to see
    WHICH 14, so the column could be believed or disbelieved but never
    checked.

    Formatted here rather than on the screen, as the headline and the detail
    already are. The screen holds no rules and does no arithmetic, so there is
    one place a figure can be wrong.
    """

    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    total: str | None = None
    """The figure the rule actually fired on, so a reader who adds the column
    up has something to agree with."""
    note: str | None = None
    """What was left out, and why -- never silence."""


@dataclass(frozen=True)
class Finding:
    code: str
    headline: str
    detail: str
    evidence: tuple[str, ...]
    table: EvidenceTable | None = None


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


def _d(value: date | None) -> str:
    return value.isoformat() if value else "not recorded"


def _stock_working(facts: LineFacts, day: date) -> EvidenceTable | None:
    """The rewind as arithmetic: today's shelf, less what has moved since.

    Only where something HAS moved since. On a line captured the hour it was
    raised the figure was read, not rebuilt, and a table of no movements would
    dress a plain reading up as a calculation.
    """
    groups = asof.moves_after(list(facts.moves), day) if facts.moves else []
    if not groups or facts.stock_today is None:
        return None

    # Signed: a movement that took stock OFF the shelf is negative, so the net
    # is usually negative too. Said as "less -3" the arithmetic was correct and
    # unreadable -- subtracting a negative is the one sum a reader stops on,
    # and this card is shown to clients (9-Dec-2026). The sign is turned into
    # a word instead, so the sentence says what happened rather than how it is
    # calculated.
    moved = sum((g.quantity for g in groups), Decimal(0))
    left = -moved
    if left > 0:
        sum_said = (
            f"{_n(facts.stock_today)} on the shelf today, plus the {_n(left)} that have "
            f"left since {day} = {_n(facts.usable_stock_on_day)} that day"
        )
    elif left < 0:
        sum_said = (
            f"{_n(facts.stock_today)} on the shelf today, less the {_n(-left)} that have "
            f"arrived since {day} = {_n(facts.usable_stock_on_day)} that day"
        )
    else:
        sum_said = (
            f"{_n(facts.stock_today)} on the shelf today, and what has moved since {day} "
            f"cancels out = {_n(facts.usable_stock_on_day)} that day"
        )

    return EvidenceTable(
        columns=("Movement type", "Postings", "Quantity"),
        rows=tuple((g.movement_type, str(g.count), _n(g.quantity)) for g in groups),
        total=sum_said,
        note="Movements are taken off from today backwards; SAP keeps no stock history.",
    )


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
                    table=_stock_working(facts, day),
                )
            )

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
