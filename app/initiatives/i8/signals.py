"""What the register noticed about a part, and the evidence for it.

The register lists every 80-series requisition line: 7,889 of them on the
24-Nov-2026 production export, about 85% of them finished. A ledger that size
is only worth opening if it can say which rows are worth a look, so this is
where the register earns its place.

Two rules, and the list of what must NOT be a rule is as load-bearing as the
rules themselves.

**Not a signal: a refurbished unit on the shelf while this one is out for
repair.** That IS the rotable cycle -- swap in the good unit, send the failed
one out. 17 register lines looked like this on the 19-Nov-2026 prod analysis
and not one was a problem.

**Not a signal: more than one repair open for the same part, on its own.**
Normal where a site runs several identical units: 21 parts, 77 lines. It
matters only when the requests never move, which is :data:`UNORDERED_BACKLOG`
below -- backlog and duplication together, never duplication alone.

**Not a signal: "a repair was in flight when this was bought".** The obvious
rule, and it misfires. Of 44 open repair PO lines on prod, 4 had a future due
date: 21 were overdue and 19 had no promised date at all. So a repair being
"in flight" is true of most new purchases, and in nearly every case buying was
the right call because the repair was months late. A flag that fires on
correct decisions is one people learn to ignore, which is why
:data:`REPAIR_STILL_OUT` states how late the repair is rather than that it
exists.

No database here, and no I/O: these are rules over what the build already
assembled (``Snapshot.history_for_material``), so they are unit-tested
directly and run once per build rather than per request.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Iterable, Sequence

from app.initiatives.i8.config import I8Settings
from app.initiatives.i8.register import (
    NEW_PURCHASE,
    ORDERED_OPEN,
    PR_RAISED,
    REPAIR,
    RFQ_RAISED,
)

#: A new purchase was raised while the repair it replaces was still at the
#: vendor, and that repair is past its promised date.
REPAIR_STILL_OUT = "REPAIR_STILL_OUT"

#: Several requests for this part are waiting with no purchase order, the
#: oldest of them for a long time. Backlog and duplication together.
UNORDERED_BACKLOG = "UNORDERED_BACKLOG"

#: A repair of this part was ordered for more than a new one costs.
REPAIR_ABOVE_NEW_PRICE = "REPAIR_ABOVE_NEW_PRICE"

SIGNAL_CODES: tuple[str, ...] = (
    REPAIR_STILL_OUT,
    UNORDERED_BACKLOG,
    REPAIR_ABOVE_NEW_PRICE,
)

#: How many waiting requests it takes before the backlog is worth naming. Two,
#: because one request waiting is a queue and two for the same part is a queue
#: nobody is working. A setting would be one more thing to tune blind; raise
#: this to a setting the first time somebody asks for a different number.
BACKLOG_MINIMUM = 2


@dataclass(frozen=True)
class Signal:
    """One thing worth a look, with what it was built from.

    ``evidence`` is not decoration. Every one of these points at a decision
    somebody made, and the first question a reader asks is "says who?" -- so
    the documents and dates that produced it travel with it.
    """

    code: str
    headline: str
    detail: str
    evidence: tuple[str, ...]


def _days(earlier: date | None, later: date | None) -> int | None:
    if earlier is None or later is None:
        return None
    return (later - earlier).days


def _document(entry) -> str:
    if entry.purchase_order:
        return f"PO {entry.purchase_order}/{entry.order_item or ''}".rstrip("/")
    if entry.purchase_requisition:
        return f"PR {entry.purchase_requisition}/{entry.requisition_item or ''}".rstrip("/")
    return "an unnumbered line"


def waiting_requests(history: Iterable) -> list:
    """The entries with no purchase order: raised, and still only asked for."""
    return [entry for entry in history if entry.status in (PR_RAISED, RFQ_RAISED)]


def repairs_still_out(history: Iterable) -> list:
    """Repairs SAP still has open: ordered, not yet marked delivery-completed."""
    return [
        entry
        for entry in history
        if entry.line_type == REPAIR and entry.status == ORDERED_OPEN
    ]


def signals_for(
    history: Sequence,
    *,
    today: date,
    new_price: Decimal | None = None,
    cfg: I8Settings | None = None,
) -> tuple[Signal, ...]:
    """What is worth saying about one material at one plant.

    ``history`` is a ``Snapshot.history_for_material`` result: everything asked
    for on that part, newest first. ``new_price`` is what one costs new at this
    plant (MBEW ``NEW``), or None where SAP does not price it -- which includes
    the R1.00 placeholder, so a placeholder can never make a repair look
    extravagant.
    """
    found: list[Signal] = []

    # --- the repair that has not come back ---------------------------------
    #
    # Only raised against a purchase, and only when the repair is LATE. A
    # repair that is merely still running is the system working.
    newest_purchase = next(
        (entry for entry in history if entry.line_type == NEW_PURCHASE), None
    )
    if newest_purchase is not None:
        for repair in repairs_still_out(history):
            if repair.raised_at and newest_purchase.raised_at:
                if repair.raised_at > newest_purchase.raised_at:
                    continue  # raised after the purchase: it replaces nothing
            overdue = _days(repair.due_date, today)
            if overdue is None or overdue <= 0:
                continue
            open_for = _days(repair.raised_at, today)
            found.append(
                Signal(
                    code=REPAIR_STILL_OUT,
                    headline="The repair it replaces is still at the vendor",
                    detail=(
                        f"A repair of this part is {overdue} days past its promised date"
                        + (f", and has been open {open_for} days" if open_for else "")
                        + ". Buying new may well be right; the unit at the vendor is "
                        "the thing to chase."
                    ),
                    evidence=(
                        f"{_document(repair)} -- promised {repair.due_date}, not delivery-completed",
                        f"{_document(newest_purchase)} -- raised {newest_purchase.raised_at}",
                    ),
                )
            )
            break

    # --- requests nobody has ordered ---------------------------------------
    waiting = waiting_requests(history)
    if len(waiting) >= BACKLOG_MINIMUM:
        oldest = min(
            (entry for entry in waiting if entry.raised_at),
            key=lambda entry: entry.raised_at,
            default=None,
        )
        age = _days(oldest.raised_at, today) if oldest else None
        found.append(
            Signal(
                code=UNORDERED_BACKLOG,
                headline=f"{len(waiting)} requests for this part, none ordered",
                detail=(
                    (
                        f"The oldest has been waiting {age} days. "
                        if age is not None
                        else "None of them has a purchase order. "
                    )
                    + "Several requests for one part is ordinary where a site runs "
                    "identical units; several that nobody has ordered is not."
                ),
                evidence=tuple(
                    f"{_document(entry)} -- raised {entry.raised_at or 'date not recorded'}"
                    for entry in waiting[:5]
                ),
            )
        )

    # --- a repair dearer than a replacement --------------------------------
    #
    # Only against a real price. MBEW carries R1.00 as a placeholder on parts
    # nobody has priced, and comparing against that would flag every repair
    # ever ordered.
    if new_price is not None and new_price > 0:
        dearest = max(
            (
                entry
                for entry in history
                if entry.line_type == REPAIR and entry.value and entry.value > new_price
            ),
            key=lambda entry: entry.value,
            default=None,
        )
        if dearest is not None:
            over = (dearest.value / new_price * 100).quantize(Decimal("1"))
            found.append(
                Signal(
                    code=REPAIR_ABOVE_NEW_PRICE,
                    headline="A repair of this part cost more than a new one",
                    detail=(
                        f"The repair was ordered at {dearest.value:,.2f} against a new "
                        f"price of {new_price:,.2f} -- {over}% of replacing it. Worth "
                        "checking the price unit on the order before reading it as a "
                        "loss, but as it stands repairing cost more than buying."
                    ),
                    evidence=(
                        f"{_document(dearest)} -- raised {dearest.raised_at or 'date not recorded'}",
                        f"MBEW NEW at this plant -- {new_price:,.2f}",
                    ),
                )
            )

    return tuple(found)
