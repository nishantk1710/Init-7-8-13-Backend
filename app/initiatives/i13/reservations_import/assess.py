"""Each imported row's verdict, saving, reason and working (pure).

``assess_non_ai`` judges a reservation raised directly in SAP from its "AI on
the day" sizing (stock, open PO and the assistant's quantity as they stood the
day it was created; :mod:`.rule` ``judge``). ``assess_ai`` judges one made
through the assistant from what its request recorded at submit
(``quantity_saving`` + ``quantity_suggestion``; :mod:`.rule` ``judge_ai``).

Both return an :class:`Assessment`: what the tab shows in the Session /
Verdict column and the Saving column, and the lines of the row's Details
panel, so the screen only displays.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

from app.initiatives.i13.reservations_import import rule
from app.initiatives.i13.reservations_import.rule import qty, rand

ZERO = Decimal(0)

#: verdict_class values, Non-AI then assistant.
DISAGREE = "disagree"
COVERED = "covered"
JUSTIFIED = "justified"
SAME_HIGHER = "same-higher"
NOT_JUDGED = "not-judged"
AI_SAVED = "ai-saved"
AI_NO_SAVING = "ai-no-saving"
AI_NO_RECORD = "ai-no-record"

NON_AI_CLASSES = (DISAGREE, COVERED, JUSTIFIED, SAME_HIGHER, NOT_JUDGED)
AI_CLASSES = (AI_SAVED, AI_NO_SAVING, AI_NO_RECORD)


@dataclass
class Assessment:
    kind: str  # "non_ai" | "ai"
    verdict: str
    verdict_class: str
    note: str
    reason: str
    saving_units: Decimal | None = None
    saving_value: Decimal | None = None
    unit_price: Decimal | None = None
    workings: list[tuple[str, str]] = field(default_factory=list)
    formula: list[str] = field(default_factory=list)
    assistant_reason: str | None = None

    def to_json(self) -> dict:
        def n(v: Decimal | None) -> str | None:
            return None if v is None else format(v.normalize(), "f")

        return {
            "kind": self.kind,
            "verdict": self.verdict,
            "verdict_class": self.verdict_class,
            "note": self.note,
            "reason": self.reason,
            "saving_units": n(self.saving_units),
            "saving_value": n(self.saving_value),
            "unit_price": n(self.unit_price),
            "workings": [{"label": a, "value": b} for a, b in self.workings],
            "formula": self.formula,
            "assistant_reason": self.assistant_reason,
        }


def dec(raw) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _money(value: Decimal | None) -> str:
    return rand(value) if value is not None else "no price"


def excluded(material: str, prefixes: tuple[str, ...]) -> bool:
    bare = (material or "").strip().lstrip("0")
    return any(p and bare.startswith(p) for p in prefixes)


# --- Non-AI --------------------------------------------------------------------

NON_AI_FORMULA = [
    "Available = stock on hand + open PO that day (after what earlier reservations that day took)",
    "Bought new = reserved − available, never below 0",
    "Needed = issued − available, never below 0 (bought and used)",
    "Saving = (bought new − the larger of the AI quantity and needed) × MBEW unit price",
]


def not_judged(why: str, note: str) -> Assessment:
    return Assessment("non_ai", "Not judged", NOT_JUDGED, note, why)


def why_not_sized(
    *, material: str, created_on: date | None, prefixes: tuple[str, ...], sized_from: date | None,
    sized_to: date | None,
) -> Assessment:
    """A Non-AI row with no sizing: why, in a label and a sentence."""
    if excluded(material, prefixes):
        bare = (material or "").strip().lstrip("0")
        if any(p and len(p) >= 6 and bare.startswith(p) for p in prefixes):
            return not_judged("Left out of the verdict by hand (see the loader's --exclude).", "Left out")
        return not_judged(
            "Ore, concentrate, reagent or tailings material (series 1, 2, 3, 4 or 9): left out of the verdict.",
            "Reagent / production",
        )
    if created_on is None:
        return not_judged(
            "SAP sent no created date (RESB-CRDAT), so the stock that day cannot be rebuilt.", "No created date"
        )
    if sized_from is not None and created_on < sized_from:
        return not_judged(
            f"Created before {sized_from:%d %b %Y}: the verdict covers reservations from then on.",
            f"Before {sized_from:%d %b %Y}",
        )
    if sized_to is not None and created_on > sized_to:
        return not_judged(
            f"Created after the sizing run (it covers up to {sized_to:%d %b %Y}): not sized yet.",
            "Not sized yet",
        )
    return not_judged("The sizing run has no row for this reservation item.", "Not sized")


def assess_non_ai(sizing: dict, *, reserved: Decimal, issued: Decimal) -> Assessment:
    """Judge one Non-AI reservation item from its sizing row (the preview
    CSV's columns), with the reserved and issued quantities the ledger shows."""
    outcome = (sizing.get("outcome") or "").strip()
    suggested = dec(sizing.get("suggested"))
    stock, po, claimed = dec(sizing.get("stock_on_day")), dec(sizing.get("open_po_on_day")), dec(sizing.get("claimed_same_day"))
    price = dec(sizing.get("unit_price"))
    sized_reserved = dec(sizing.get("reserved"))
    if outcome in (rule.AI_LOWER, rule.SAME, rule.AI_HIGHER) and suggested is not None and sized_reserved != reserved:
        # Reserved quantity changed in SAP since the sizing run: compare again.
        outcome = rule.AI_LOWER if suggested < reserved else rule.SAME if suggested == reserved else rule.AI_HIGHER
    j = rule.judge(
        outcome=outcome, reserved=reserved, suggested=suggested, issued=issued, stock_on_day=stock,
        open_po_on_day=po, claimed_same_day=claimed, unit_price=price,
    )
    if j.verdict == rule.WE_DISAGREE:
        cls = DISAGREE
        # The amount is in the Saving column: the line says what happened.
        note = f"{qty(j.bought_new)} bought new · AI {qty(suggested)}"
    elif outcome == rule.AI_LOWER:
        cls = COVERED if (j.bought_new or ZERO) <= 0 else JUSTIFIED
        note = "Covered by stock: nothing to buy" if cls == COVERED else "Needed: it was used"
    elif outcome in (rule.SAME, rule.AI_HIGHER):
        cls = SAME_HIGHER
        note = "AI agrees" if outcome == rule.SAME else "AI would have suggested more"
    elif j.verdict == rule.GUIDE:
        # No firm quantity to compare with (user, 15 Dec 2026): Not judged,
        # with the reason as its note; the workings still show the day.
        cls, note = NOT_JUDGED, "Used in bursts: guide only"
    else:
        cls, note = NOT_JUDGED, "Too little history for a suggestion"

    available = j.available
    needed = max(issued - (available or ZERO), ZERO)
    workings = [
        ("Reserved", qty(reserved)),
        ("Stock on hand that day", qty(stock)),
        ("Open PO that day", qty(po)),
    ]
    if claimed:
        workings.append(("Reserved earlier that day", qty(claimed)))
    workings += [
        ("Available", qty(available)),
        ("Bought new", qty(j.bought_new)),
        ("AI would have bought", qty(suggested) if suggested is not None else "No quantity"),
        ("Issued so far", qty(issued)),
        ("Needed (issued beyond available)", qty(needed)),
        ("Too many", qty(j.saving_qty)),
        ("Unit price (MBEW)", _money(price)),
        ("Saving", rand(j.saving_value) if j.saving_value is not None else ("none" if j.saving_qty == 0 else "no price")),
    ]
    pattern = (sizing.get("pattern") or "").strip()
    window = (sizing.get("window_months") or "").strip()
    if pattern or window:
        workings.append(("Demand pattern · window", " · ".join(x for x in (pattern.lower(), f"{window} month(s)" if window else "") if x)))
    return Assessment(
        "non_ai", "Not judged" if cls == NOT_JUDGED else j.verdict, cls, note, j.saving_reason,
        saving_units=j.saving_qty, saving_value=j.saving_value, unit_price=price,
        workings=workings, formula=NON_AI_FORMULA,
        assistant_reason=(sizing.get("reason") or "").strip() or None,
    )


# --- through the assistant -------------------------------------------------------

AI_FORMULA = [
    "Needed = what the requester typed before the suggestion was shown",
    "Counted from = the larger of the locked quantity and what SAP reserved",
    "Saved = (needed − counted from) × MBEW unit price, never below 0",
]


def assess_ai(record: dict | None, *, sap_reserved: Decimal) -> Assessment:
    """Judge one reservation made through the assistant from what its request
    line recorded at submit (``None``: nothing was recorded)."""
    if not record:
        return Assessment(
            "ai", "No record", AI_NO_RECORD, "No saving recorded",
            "No saving was recorded for this session: savings are recorded from 3 Nov 2026, "
            "on request lines submitted from the request screen.",
        )
    required = dec(record.get("required_quantity")) or ZERO
    suggested = dec(record.get("suggested_quantity"))
    final = dec(record.get("final_quantity")) or ZERO
    price = dec(record.get("unit_price"))
    j = rule.judge_ai(
        required=required, suggested=suggested, final=final, choice=record.get("quantity_choice"),
        decision=record.get("decision"), sap_reserved=sap_reserved, unit_price=price,
    )
    if j.saving_qty > 0:
        cls, verdict = AI_SAVED, "Saved"
        note = f"Needed {qty(required)} · reserved {qty(j.counted_from)}"
    else:
        cls, verdict = AI_NO_SAVING, "No saving"
        note = "No suggestion" if suggested is None else "Reserved what was needed"
    if record.get("decision") == "not_needed":
        locked = "Not needed (0)"
    else:
        locked = f"{qty(final)} ({'own number' if record.get('quantity_choice') == 'own' else 'the suggestion'})"
    workings = [
        ("Needed (typed before the suggestion)", qty(required)),
        ("Stock on hand then", qty(dec(record.get("stock_on_hand")))),
        ("Open PO then", qty(dec(record.get("open_po_quantity")))),
        ("Assistant suggested", qty(suggested) if suggested is not None else "No suggestion"),
        ("Locked", locked),
        ("Reserved in SAP", qty(sap_reserved)),
        ("Counted from", qty(j.counted_from)),
        ("Saved", qty(j.saving_qty)),
        ("Unit price (MBEW)", _money(price)),
        ("Saved value", rand(j.saving_value) if j.saving_value is not None else ("none" if j.saving_qty == 0 else "no price")),
    ]
    return Assessment(
        "ai", verdict, cls, note, j.saving_reason,
        saving_units=j.saving_qty, saving_value=j.saving_value, unit_price=price,
        workings=workings, formula=AI_FORMULA,
        assistant_reason=(record.get("suggestion_reason") or "").strip() or None,
    )
