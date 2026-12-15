"""The verdict and the saving for one reservation item.

The assistant's quantity is what it would have had **bought new**: its need
for the window less the stock and open PO on the day. So the saving compares
it with what the reservation had bought new, not with what was reserved:

* available  = stock on the day + dependable open PO on the day (after what
  earlier reservations of the material raised that day reserved first);
* bought new = reserved - available, never below 0. A reservation the shelf
  (or an order already on its way) covered bought nothing: it was issued from
  stock, and no money was saved or lost;
* needed     = issued so far - available, never below 0: buying that was
  needed after all, because that much was used;
* saving qty = bought new - the larger of the assistant's quantity and needed,
  never below 0; saving value = saving qty x the I07 (MBEW) unit price.

The verdict is decided the same way: "We disagree" only where the assistant
would have bought less than was bought new and that much was not used, i.e.
where there is a saving. An "AI lower" reservation the stock or an open PO
covered, or whose buying was needed after all, is "No concern": the assistant
agrees with what happened. "Same" / "AI higher" are "No concern"; "Guide only"
(used in bursts) never counts a saving; too little history gives no number at
all.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

ZERO = Decimal(0)

AI_LOWER = "AI lower"
SAME = "Same"
AI_HIGHER = "AI higher"
GUIDE_ONLY = "Guide only"
NOT_ENOUGH = "Not enough history"
NO_SUGGESTION = "No suggestion"
OUTCOMES = (AI_LOWER, SAME, AI_HIGHER, GUIDE_ONLY, NOT_ENOUGH, NO_SUGGESTION)

WE_DISAGREE = "We disagree"
NO_CONCERN = "No concern"
GUIDE = "Guide only"
NOT_ENOUGH_TO_TELL = "Not enough to tell"


@dataclass(frozen=True)
class Judged:
    verdict: str
    available: Decimal | None
    bought_new: Decimal | None
    saving_qty: Decimal
    saving_value: Decimal | None
    saving_reason: str


def qty(value: Decimal | None) -> str:
    """A quantity for a sentence: up to 2 decimals, no trailing zeros."""
    if value is None:
        return "—"
    text = f"{value.quantize(Decimal('0.01')):,.2f}".replace(",", " ")
    return text.rstrip("0").rstrip(".") if "." in text else text


def rand(value: Decimal) -> str:
    return "R " + f"{value:,.0f}".replace(",", " ")


def judge(
    *,
    outcome: str,
    reserved: Decimal,
    suggested: Decimal | None,
    issued: Decimal,
    stock_on_day: Decimal | None,
    open_po_on_day: Decimal | None,
    claimed_same_day: Decimal | None,
    unit_price: Decimal | None,
) -> Judged:
    stock = max(stock_on_day or ZERO, ZERO)
    po = max(open_po_on_day or ZERO, ZERO)
    known = stock_on_day is not None or open_po_on_day is not None
    available = stock + po if known else None
    bought = max(reserved - (available or ZERO), ZERO)
    issued = max(issued, ZERO)
    have = (
        f"{qty(available)} available ({qty(stock)} stock + {qty(po)} open PO"
        + (f", after {qty(claimed_same_day)} reserved earlier that day" if claimed_same_day else "")
        + ")"
        if known
        else "stock on the day not known"
    )

    if outcome == AI_LOWER:
        ai = max(suggested or ZERO, ZERO)
        needed = max(issued - (available or ZERO), ZERO)
        saving_qty = max(bought - max(ai, needed), ZERO)
        value = saving_qty * unit_price if saving_qty > 0 and unit_price and unit_price > 0 else None
        if bought == 0:
            cover = "issued from stock" if stock >= reserved else "covered by stock and a PO already on order"
            why = (
                f"Reserved {qty(reserved)}, {have}: {cover}, nothing bought new. "
                f"The assistant would not have bought new either, so no concern and no saving."
            )
        elif saving_qty > 0:
            used = f", {qty(issued)} issued so far" if issued > 0 else ", none issued yet"
            priced = f" × {rand(unit_price)} = {rand(value)}" if value is not None else " (no price, so no rand value)"
            why = (
                f"Reserved {qty(reserved)}, {have}: {qty(bought)} bought new. "
                f"The assistant would have bought {qty(ai)}{used}: {qty(saving_qty)} too many{priced}."
            )
        elif needed >= ai and needed > 0:
            why = (
                f"Reserved {qty(reserved)}, {have}: {qty(bought)} bought new, and {qty(issued)} has been issued, "
                f"so {qty(needed)} of it was needed: the assistant's {qty(ai)} would have been short. No saving."
            )
        else:
            why = (
                f"Reserved {qty(reserved)}, {have}: {qty(bought)} bought new; the assistant would have bought "
                f"{qty(ai)}, no less. No saving."
            )
        verdict = WE_DISAGREE if saving_qty > 0 else NO_CONCERN
        return Judged(verdict, available, bought, saving_qty, value, why)

    if outcome in (SAME, AI_HIGHER):
        word = "the same" if outcome == SAME else "more"
        why = f"The assistant would have suggested {word} ({qty(suggested)}); reserved {qty(reserved)}, {have}."
        return Judged(NO_CONCERN, available, bought, ZERO, None, why)
    if outcome == GUIDE_ONLY:
        why = f"Used in bursts: the assistant gives a guide of {qty(suggested)} only, so no saving is counted."
        return Judged(GUIDE, available, bought, ZERO, None, why)
    why = "Used in fewer than 5 of the 24 months before: the assistant gives no quantity."
    return Judged(NOT_ENOUGH_TO_TELL, available, bought, ZERO, None, why)


# --- reservations made through the assistant ---------------------------------


@dataclass(frozen=True)
class AiJudged:
    #: What the saving counts from: the larger of the locked quantity and what SAP reserved.
    counted_from: Decimal
    saving_qty: Decimal
    saving_value: Decimal | None
    saving_reason: str


def judge_ai(
    *,
    required: Decimal,
    suggested: Decimal | None,
    final: Decimal,
    choice: str | None,
    decision: str | None,
    sap_reserved: Decimal,
    unit_price: Decimal | None,
) -> AiJudged:
    """What the assistant saved on one reservation made through it.

    The requester typed what they needed **before** the suggestion was shown
    (``required``), then locked the suggestion or their own number
    (``final``; 0 for a line marked not needed). The saving is what they would
    have reserved less what was reserved -- counted from the larger of the
    locked quantity and what SAP was actually reserved at, so a reservation
    keyed in above the plan saves only down to what SAP holds -- never below 0,
    at the I07 (MBEW) unit price recorded at submit. No suggestion: nothing is
    counted, as on the request screen.
    """
    required = max(required, ZERO)
    final = max(final, ZERO)
    sap = max(sap_reserved, ZERO)
    counted_from = max(final, sap)
    if suggested is None:
        why = (
            f"Needed {qty(required)}; the assistant had too little history to suggest a quantity, "
            "so nothing is counted as saved."
        )
        return AiJudged(counted_from, ZERO, None, why)
    saving_qty = max(required - counted_from, ZERO)
    value = saving_qty * unit_price if saving_qty > 0 and unit_price and unit_price > 0 else None
    if decision == "not_needed":
        locked = "marked it not needed (0)"
    elif choice == "own":
        locked = f"kept their own {qty(final)}"
    else:
        locked = f"took the suggestion of {qty(final)}"
    why = (
        f"Needed {qty(required)} (typed before the suggestion was shown); the assistant suggested "
        f"{qty(suggested)} and the requester {locked}; SAP reserved {qty(sap)}."
    )
    if sap > final:
        why += f" SAP holds more than was locked, so the saving counts from {qty(sap)}."
    if saving_qty > 0:
        priced = f" × {rand(unit_price)} = {rand(value)}" if value is not None else " (no price, so no rand value)"
        why += f" Saved {qty(saving_qty)}{priced}."
    else:
        why += " Nothing saved."
    return AiJudged(counted_from, saving_qty, value, why)
