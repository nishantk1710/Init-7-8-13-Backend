"""The reservation quantity behind a quantity suggestion (user review, Dec 2026, observation 10).

The suggestion engines (``quantity``, ``demand_pattern``) size what to **buy**:
the need for the window less stock on hand and open PO. But a reservation is
the **whole** quantity: SAP meets it from stock and open PO first and raises a
PR only for the rest. Reserving the suggested 4 against 5 in stock buys
nothing; to buy 4 more the reservation must be 5 + 4 = 9.

Behind ``I13_QTY_RESERVE_GROSS`` (off), the suggestion the requester locks is
this reservation quantity:

* something to buy (``buy`` > 0): stock + open PO, rounded up to a whole unit,
  plus ``buy`` -- SAP then raises a PR for ``buy``;
* nothing to buy: the smaller of what the requester needs and stock + open
  PO, rounded down -- issued from stock, no PR. 0 means nothing to reserve.

Pure: Decimal in, Decimal out. The request screen repeats it in
``lines.ts`` (``reserveOf``), step for step.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

ZERO = Decimal("0")


def held_of(stock_on_hand: Decimal | None, open_po_quantity: Decimal | None) -> Decimal:
    """Stock on hand plus open PO, an unknown figure counted as 0."""
    return (stock_on_hand or ZERO) + (open_po_quantity or ZERO)


def reserve_quantity(buy: Decimal, held: Decimal, required: Decimal) -> Decimal:
    """The reservation that makes SAP buy ``buy``, or -- with nothing to buy --
    the part of ``required`` that stock and open PO cover. See the module docstring."""
    held = max(held, ZERO)
    if buy > ZERO:
        return held.to_integral_value(rounding=ROUND_CEILING) + buy
    return min(required, held.to_integral_value(rounding=ROUND_FLOOR))


__all__ = ["held_of", "reserve_quantity"]
