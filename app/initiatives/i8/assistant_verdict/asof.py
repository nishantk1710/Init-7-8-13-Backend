"""Plant stock and open supply as they stood at the start of a past day. Pure.

The register judges decisions people made months ago, and the only stock figure
SAP hands over is today's. MARD is a balance, not a history: it says what is on
the shelf now and nothing about what was on it the morning somebody decided to
buy a new unit. Every rule in :mod:`.rules` needs that second number, so this
module rebuilds it -- today's balance less every movement posted on or after
the day.

Ported from Initiative 13's ``non_ai_suggestion/asof.py`` (branch
``feat/i13-non-ai-pattern-suggestion``, 2-Dec-2026), which solved the same
problem for reservations. The function names and return shapes are deliberately
kept: when that branch merges these should become one module under
``app/shared/`` rather than two that drifted. Three things are I08's own and
are marked where they appear -- the special-stock exclusion, the usable/damaged
split, and dating a line from ``v_ekpo.erdat``.

What the port keeps, because it was learned the hard way
-------------------------------------------------------
**A PO line is dated by the line, not by the order.** EKKO-AEDAT alone dates a
line added months later to an old order back to the order, and counts supply
that did not exist yet. I13 traced a false saving to exactly that (reservation
2061710/1). EKPO's own creation date wins where the extract carries it -- and
on this extract it does, as ``v_ekpo.erdat``.

**Rebuilt stock never goes negative.** MSEG does not reach back to the
beginning of time, so rewinding far enough always runs out of movements. A
negative is not a finding about the plant, it is the extract ending. Zero is
the honest floor, and ``came_out_negative`` says the answer IS a floor rather
than a measurement -- which the rules read as "cannot tell", never as "they had
nothing on the shelf".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum

ZERO = Decimal("0")

#: Movements that shuffle stock between unrestricted, quality inspection and
#: blocked *inside one plant*. Both halves are posted, so they net to zero at
#: plant level -- measured on this extract, on 80-series parts: 311 posts 475
#: debit rows and 475 credit, 321 posts 470 and 470, 343 posts 475 and 475. The
#: rewind is therefore right without special-casing them. Unrestricted stock
#: alone does move, though, so a rule leaning on that figure is told through
#: ``stock_type_move_after``.
STOCK_TYPE_MOVES = frozenset(
    {"321", "322", "323", "324", "325", "326", "331", "332", "333", "334",
     "335", "336", "343", "344", "349", "350"}
)


class PoState(str, Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    """ELIKZ = X, or deleted: nothing more will arrive."""
    NOT_AN_ORDER = "NOT_AN_ORDER"
    """Contract or RFQ, or ordered quantity 0: never open supply."""


def line_created_on(
    line_date: date | None, order_created: date | None, requisition_date: date | None
) -> date | None:
    """When a PO line came to exist, as well as the extract can say.

    EKPO's own creation date when present; otherwise the later of the order's
    creation date and its requisition's date, because a line cannot exist
    before either of those. None when nothing dates it at all.
    """
    if line_date is not None:
        return line_date
    known = [d for d in (order_created, requisition_date) if d is not None]
    return max(known) if known else None


@dataclass(frozen=True)
class StockMove:
    """One plant-level movement, already signed and already filtered.

    I08's own. :mod:`.sources` drops every row carrying a special-stock
    indicator before building these. A 541 posts TWO rows -- the plant side
    (SHKZG H, no SOBKZ) and the vendor side (SHKZG S, SOBKZ O) -- and only the
    first moves what is on the shelf. Counting both nets a dispatch to zero,
    and the rewind then silently stops seeing repairs leave the plant at all.
    """

    posted: date
    quantity: Decimal
    """Signed: + into plant stock, - out of it."""
    movement_type: str


@dataclass(frozen=True)
class MoveGroup:
    """Movements of one type posted on or after the day, for the working."""

    movement_type: str
    count: int
    quantity: Decimal


@dataclass(frozen=True)
class PoLine:
    po_number: str
    po_item: str
    created_on: date | None
    ordered: Decimal
    state: PoState
    receipts: list[tuple[date, Decimal]] = field(default_factory=list)
    """Goods receipts, signed -- reversals and returns negative."""
    promised: date | None = None
    """The earliest EKET schedule line. I08's own, and optional so the ported
    functions above behave exactly as I13's do without it."""


@dataclass(frozen=True)
class PoContribution:
    """One PO line, what it added to open supply on the day, and why not."""

    po_number: str
    po_item: str
    created_on: date | None
    promised: date | None
    """When the vendor said it would arrive -- the date a reader checks the
    working against, and the reason a line counted or did not."""
    ordered: Decimal
    state: str
    received_before: Decimal
    counted: Decimal
    note: str


def stock_as_of(
    current: Decimal | None, moves: list[StockMove], day: date
) -> tuple[Decimal | None, bool, bool]:
    """``(stock, came_out_negative, stock_type_move_after)`` at the START of ``day``.

    Today's balance less every movement posted on or after the day. "On or
    after" rather than "after": a movement posted on the day itself happened
    after the morning the decision was taken, so it comes off too.
    """
    later = [m for m in moves if m.posted >= day]
    type_move = any(m.movement_type in STOCK_TYPE_MOVES for m in later)
    if current is None and not moves:
        return None, False, type_move
    stock = (current or ZERO) - sum((m.quantity for m in later), ZERO)
    if stock < ZERO:
        return ZERO, True, type_move
    return stock, False, type_move


def _counted(line: PoLine, day: date) -> tuple[Decimal, Decimal]:
    """``(received before the day, open quantity counted on the day)``."""
    received = sum((q for posted, q in line.receipts if posted < day), ZERO)
    ordered = line.ordered
    if line.state is PoState.CLOSED:
        # Closed since the day, and SAP does not carry the closing date. The
        # remainder was never coming, so the line is credited only with what it
        # went on to actually receive.
        ordered = min(ordered, max(sum((q for _, q in line.receipts), ZERO), ZERO))
    return received, max(ordered - received, ZERO)


def open_po_as_of(lines: list[PoLine], day: date) -> tuple[Decimal, int]:
    """``(open quantity, lines contributing)`` at the start of ``day``.

    A line created on or after the day did not exist yet. An undated line is
    left OUT: supply we cannot date would make the buyer look worse than they
    were, and being fair to them is the whole point of this module.
    """
    total, count = ZERO, 0
    for line in lines:
        if line.state is PoState.NOT_AN_ORDER or line.created_on is None or line.created_on >= day:
            continue
        _, open_qty = _counted(line, day)
        if open_qty > 0:
            total += open_qty
            count += 1
    return total, count


def dependable_po_as_of(lines: list[PoLine], day: date) -> tuple[Decimal, int]:
    """``(open quantity, lines)`` at the start of ``day``, counting only supply
    the buyer could actually have relied on.

    I08's own, and the reason it exists is a lesson paid for once already: an
    order that has blown its promised date is not supply, it is a problem. Of 44 open repair PO lines on
    the 19-Nov-2026 prod analysis, 21 were overdue and 19 had never been given
    a date -- so "something was already on order" is true of most purchases and
    says nothing about whether raising another was wrong.

    A line with no promised date is therefore left out too, exactly as
    :data:`.rules.REPAIR_DUE_BACK` declines to fire on a repair nobody promised
    a date for. The same evidence has to mean the same thing on both sides of
    the register, or the rules are just arguing for whichever answer we like.
    """
    total, count = ZERO, 0
    for line in lines:
        if line.state is PoState.NOT_AN_ORDER or line.created_on is None or line.created_on >= day:
            continue
        if line.promised is None or line.promised < day:
            continue  # late, or never promised: not something to rely on
        _, open_qty = _counted(line, day)
        if open_qty > 0:
            total += open_qty
            count += 1
    return total, count


def moves_after(moves: list[StockMove], day: date) -> list[MoveGroup]:
    """Movements posted on or after ``day``, grouped by type: exactly what came
    back off today's balance to reach the figure the rules were given."""
    groups: dict[str, list[Decimal]] = {}
    for m in moves:
        if m.posted >= day:
            groups.setdefault(m.movement_type, []).append(m.quantity)
    return [MoveGroup(t, len(q), sum(q, ZERO)) for t, q in sorted(groups.items())]


def po_contributions(lines: list[PoLine], day: date) -> list[PoContribution]:
    """Every PO line of the part, with what it counted on ``day`` and why.

    The note is written to be read by a buyer looking at their own line, not by
    whoever wrote the rule.

    **``counted`` sums to :func:`dependable_po_as_of`, not to**
    :func:`open_po_as_of`. This is the working shown under the rule that fires
    on the dependable figure, so the two have to agree: a reader who adds the
    column up and gets a bigger number than the headline stops believing the
    headline. It did NOT agree until 9-Dec-2026 -- the late and undated tests
    were added to ``dependable_po_as_of`` after the 19-Nov prod analysis and
    never reached here, and on that data 21 of 44 open lines were late and 19
    had no date at all, so the two figures were far apart.
    """
    out: list[PoContribution] = []
    for line in sorted(lines, key=lambda x: (x.created_on or date.max, x.po_number, x.po_item)):
        received, counted = _counted(line, day)
        note = ""
        if line.state is PoState.NOT_AN_ORDER:
            counted, note = ZERO, "Contract or RFQ: never open supply"
        elif line.created_on is None:
            counted, note = ZERO, "No creation date: left out"
        elif line.created_on >= day:
            counted, note = ZERO, "Created on or after the day"
        elif counted == 0:
            note = (
                "Fully received before the day"
                if received >= line.ordered
                else "Closed since without the rest arriving: nothing more was coming"
            )
        # The two dating tests BELOW the receipt test on purpose: a line that
        # had already arrived does not count because it had arrived, and that
        # is what its reader needs told. Only a line still owing anything gets
        # judged on its date.
        elif line.promised is None:
            counted, note = ZERO, "No date ever promised: not supply to rely on"
        elif line.promised < day:
            counted, note = (
                ZERO,
                f"Promised {line.promised}, so already late that day: a problem, not supply",
            )
        elif line.state is PoState.CLOSED:
            note = "Closed since: counts only what it went on to receive"
        out.append(
            PoContribution(
                line.po_number, line.po_item, line.created_on, line.promised, line.ordered,
                line.state.value, received, counted, note,
            )
        )
    return out
