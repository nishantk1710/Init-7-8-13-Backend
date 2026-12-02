"""Stock on hand and open PO as they stood at the start of a past day. Pure.

Ported from the AI-savings replay (local branch feat/i13-ai-savings-replay,
c5877b3), with one change: a PO line is dated by the later of its order's
creation date (EKKO-AEDAT) and its requisition's date (EBAN-BADAT). The header
date alone dated a line added months later to an old order back to the order,
and counted it as supply that did not exist yet (reservation 2061710/1, a
false saving). EKPO-CREATIONDATE, where the extract has it, is the line's own
date and wins.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum

ZERO = Decimal("0")

#: Movement types that move stock between unrestricted, quality inspection and
#: blocked inside one plant. MSEG in the extract carries no stock type (INSMK),
#: so such a move nets to zero at plant level while LABST does change. A row
#: with one of these after the day is flagged, not corrected.
STOCK_TYPE_MOVES = frozenset(
    {"321", "322", "323", "324", "325", "326", "331", "332", "333", "334", "335", "336",
     "343", "344", "349", "350"}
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
    """When a PO line came to exist, as best the extract can say.

    EKPO-CREATIONDATE (``line_date``) when present; else the later of the
    order's creation date and the requisition's date -- a line cannot exist
    before either. None when none is known.
    """
    if line_date is not None:
        return line_date
    known = [d for d in (order_created, requisition_date) if d is not None]
    return max(known) if known else None


@dataclass(frozen=True)
class PoLine:
    po_number: str
    po_item: str
    created_on: date | None
    ordered: Decimal
    state: PoState
    receipts: list[tuple[date, Decimal]] = field(default_factory=list)
    """EKBE goods receipts, signed (reversals and returns negative)."""


@dataclass(frozen=True)
class StockMove:
    posted: date
    quantity: Decimal
    """Signed: + into stock, - out."""
    movement_type: str


@dataclass(frozen=True)
class MoveGroup:
    """Movements of one type posted on or after the day, for the working."""

    movement_type: str
    count: int
    quantity: Decimal


@dataclass(frozen=True)
class PoContribution:
    """One PO line, and what it added to open PO on the day."""

    po_number: str
    po_item: str
    created_on: date | None
    ordered: Decimal
    state: str
    received_before: Decimal
    counted: Decimal
    note: str


def stock_as_of(current: Decimal | None, moves: list[StockMove], day: date) -> tuple[Decimal | None, bool, bool]:
    """``(stock, came_out_negative, stock_type_move_after)`` at the start of ``day``:
    today's stock less every movement posted on or after it."""
    later = [m for m in moves if m.posted >= day]
    type_move = any(m.movement_type in STOCK_TYPE_MOVES for m in later)
    if current is None and not moves:
        return None, False, type_move
    stock = (current or ZERO) - sum((m.quantity for m in later), ZERO)
    if stock < ZERO:
        # Movements are missing from the extract; 0 is the honest floor.
        return ZERO, True, type_move
    return stock, False, type_move


def _counted(line: PoLine, day: date) -> tuple[Decimal, Decimal]:
    """``(received before the day, open quantity counted on the day)``."""
    received = sum((q for posted, q in line.receipts if posted < day), ZERO)
    ordered = line.ordered
    if line.state is PoState.CLOSED:
        # Closed since: the closing date is not in the extract, and the
        # remainder was never coming -- count only what it went on to receive.
        ordered = min(ordered, max(sum((q for _, q in line.receipts), ZERO), ZERO))
    return received, max(ordered - received, ZERO)


def open_po_as_of(lines: list[PoLine], day: date) -> tuple[Decimal, int]:
    """``(open quantity, lines contributing)`` at the start of ``day``.

    The live rule (ordered less received on every open line) as of a past day:
    a line created on or after the day did not exist yet; an undated line is
    left out (supply we cannot date would make the assistant look stingier
    than it was); a contract / RFQ never counts.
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


def moves_after(moves: list[StockMove], day: date) -> list[MoveGroup]:
    """Movements posted on or after ``day``, grouped by type: what was taken back
    off today's stock. EKBE receipts are one group, ``EKBE``."""
    groups: dict[str, list[Decimal]] = {}
    for m in moves:
        if m.posted >= day:
            groups.setdefault(m.movement_type, []).append(m.quantity)
    return [MoveGroup(t, len(q), sum(q, ZERO)) for t, q in sorted(groups.items())]


def po_contributions(lines: list[PoLine], day: date) -> list[PoContribution]:
    """Every PO line of the material, with what it counted on ``day`` and why."""
    out: list[PoContribution] = []
    for line in sorted(lines, key=lambda x: (x.created_on or date.max, x.po_number, x.po_item)):
        received, counted = _counted(line, day)
        note = ""
        if line.state is PoState.NOT_AN_ORDER:
            counted, note = ZERO, "Contract / RFQ: never open supply"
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
        elif line.state is PoState.CLOSED:
            note = "Closed since: counts only what it went on to receive"
        out.append(
            PoContribution(line.po_number, line.po_item, line.created_on, line.ordered, line.state.value,
                           received, counted, note)
        )
    return out
