"""Size one Non-AI reservation line as the assistant would have on the day it
was raised. Pure: every input is handed in, so every rule is a unit test.

The sizing itself is ``demand_pattern.suggest()`` -- the request screen's rule,
called, never re-implemented. This module only chooses its inputs:

* the day: RESB-CRDAT; a line without it is not sized (see ``Line.day``);
* the history: the 24 full months ending the month before that day (capped at
  ``I13_QTY_PATTERN_LAST_MONTH`` where an extract ends earlier, as on non-prod);
* the window: from the day to the requirement date; with no requirement date
  after the day, one month (``window_basis = DEFAULT``);
* stock on hand and open PO at the start of that day (:mod:`.asof`);

and turns its answer into the stored row: the difference from what was
reserved, and the saving at the I07 MBEW price where the suggestion counts
(never against a Lumpy guide, nor where nothing could be suggested).
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Sequence

from app.assistant.savings import UnitPrice, value_saved
from app.initiatives.i13 import demand_pattern as dp
from app.initiatives.i13.non_ai_suggestion.asof import (
    PoLine,
    StockMove,
    moves_after,
    open_po_as_of,
    po_contributions,
    stock_as_of,
)
from app.models.i13_non_ai_suggestion import (
    BASIS_BDTER,
    BASIS_CRDAT,
    CAPTURE_REBUILT,
    WINDOW_BDTER,
    WINDOW_DEFAULT,
)

ZERO = Decimal("0")

#: Bumped whenever the sizing rule or its inputs change, so stored rows are
#: sized again. The demand-pattern rule as of 30 Nov 2026 (window-sized
#: Smooth / Erratic, one-year cap on every type).
RULE_DATE = "2026-11-30"

AI_LOWER = "AI lower"
SAME = "Same"
AI_HIGHER = "AI higher"
GUIDE_ONLY = "Guide only"
NOT_ENOUGH_HISTORY = "Not enough history"
NO_SUGGESTION = "No suggestion"

OUTCOMES = (AI_LOWER, SAME, AI_HIGHER, GUIDE_ONLY, NOT_ENOUGH_HISTORY, NO_SUGGESTION)


def rule_version(level: float, history_months: int) -> str:
    return f"pattern-{RULE_DATE}/L{level:g}/H{history_months}"


@dataclass(frozen=True)
class Line:
    """One Non-AI reservation item, as RESB holds it."""

    reservation_number: str
    reservation_item: str
    material: str
    plant: str
    created_on: date | None
    requirement_date: date | None
    reserved_quantity: Decimal
    unit: str | None = None

    @property
    def day(self) -> date | None:
        """The day it was raised: RESB-CRDAT only. A line without one is not
        sized. On prod CRDAT is filled on ~every reservation since 1 Oct 2026,
        so an undated line is an older open one whose requirement date merely
        falls after go-live (3 Dec 2026: the first prod preview sized such lines
        "raised" on 31 Dec 2026, a day still to come)."""
        return self.created_on


@dataclass(frozen=True)
class DayInputs:
    """What one material at one plant brings: today's stock, the movements
    since, and its PO lines."""

    current_stock: Decimal | None
    stock_moves: list[StockMove] = field(default_factory=list)
    po_lines: list[PoLine] = field(default_factory=list)
    issue_rows: list[dict[str, Any]] = field(default_factory=list)
    """MSEG 201/261/202/262 in the ``movements`` Row shape (Matnr, Werks, Bwart,
    Menge, BudatMkpf, Rsnum, Rspos): the monthly series and the issued
    quantity where no snapshot is to hand (``preview``)."""


def history_last_month(day: date, cap: str | None) -> str:
    """The last full month before ``day``, no later than ``cap`` when set
    (an extract that ends earlier has empty months after it, not quiet ones)."""
    last = dp.last_full_month(day)
    cap = (cap or "").strip()
    return cap if cap and cap < last else last


def window_end(day: date, requirement_date: date | None) -> tuple[date, str]:
    """The window's end and where it came from: the requirement date when it is
    after the day, else one day later -- which ``window_months`` reads as one
    month."""
    if requirement_date is not None and requirement_date > day:
        return requirement_date, WINDOW_BDTER
    return day + timedelta(days=1), WINDOW_DEFAULT


def outcome_of(result: dp.PatternResult, difference: Decimal | None) -> str:
    if result.pattern == dp.UNCLASSIFIED:
        return NOT_ENOUGH_HISTORY
    if result.suggested is None or difference is None:
        return NO_SUGGESTION
    if result.advisory:
        return GUIDE_ONLY
    if difference > 0:
        return AI_LOWER
    if difference < 0:
        return AI_HIGHER
    return SAME


def _f(value: Any) -> float | None:
    return None if value is None else float(value)


def _num(value: Decimal | None) -> str | None:
    return None if value is None else format(value.normalize(), "f")


@dataclass(frozen=True)
class Sized:
    """The stored row for one line (``NonAiSuggestionRecord``'s columns)."""

    values: dict[str, Any]

    def __getitem__(self, key: str) -> Any:
        return self.values[key]


def size(
    line: Line,
    series: Sequence[dp.MonthIssue],
    last_month: str,
    inputs: DayInputs,
    price: UnitPrice,
    *,
    level: float,
    history_months: int,
) -> Sized | None:
    """The row for ``line``, or None when it has neither a raised nor a
    requirement date (there is no day to size it on)."""
    day = line.day
    if day is None:
        return None
    end, window_basis = window_end(day, line.requirement_date)

    stock, negative, type_moves = stock_as_of(inputs.current_stock, inputs.stock_moves, day)
    open_po, open_lines = open_po_as_of(inputs.po_lines, day)
    result = dp.suggest(
        series,
        stock_on_hand=stock,
        open_po_quantity=open_po,
        window_start=day,
        window_end=end,
        level=level,
    )
    c = result.classification
    difference = None if result.suggested is None else line.reserved_quantity - Decimal(result.suggested)
    outcome = outcome_of(result, difference)
    saving_qty: Decimal | None = None
    if result.counts_saving and difference is not None:
        saving_qty = max(difference, ZERO)
    workings = {
        "stock_today": _num(inputs.current_stock),
        "moves_after": [
            {"movement_type": g.movement_type, "count": g.count, "quantity": _num(g.quantity)}
            for g in moves_after(inputs.stock_moves, day)
        ],
        "open_po_lines": open_lines,
        "po_lines": [
            {**asdict(p), "created_on": p.created_on.isoformat() if p.created_on else None,
             "ordered": _num(p.ordered), "received_before": _num(p.received_before), "counted": _num(p.counted)}
            for p in po_contributions(inputs.po_lines, day)
        ],
    }
    smooth = result.pattern in (dp.SMOOTH, dp.ERRATIC)
    return Sized(
        {
            "reservation_number": line.reservation_number,
            "reservation_item": line.reservation_item,
            "material": line.material,
            "plant": line.plant,
            "created_on": day,
            "created_on_basis": BASIS_CRDAT if line.created_on else BASIS_BDTER,
            "requirement_date": line.requirement_date,
            "reserved_quantity": line.reserved_quantity,
            "unit": line.unit,
            "history_last_month": last_month,
            "series_json": json.dumps([{"month": m.month, "quantity": m.quantity} for m in series]),
            "average": result.monthly_use,
            "issue_months": c.issue_months,
            "pattern": result.pattern,
            "adi": _f(getattr(c, "adi", None)),
            "cv2": _f(getattr(c, "cv2", None)),
            "window_months": result.window_months,
            "window_basis": window_basis,
            "service_level": level,
            "z": dp.z_score(level) if smooth else None,
            "spread": result.spread,
            "buffer": result.buffer,
            "chance": result.chance,
            "plan_months": result.plan_months,
            "typical_size": result.typical_size,
            "largest_month": result.largest_month,
            "raw": result.raw,
            # The rounded-up plan before the one-year cap (suggest() keeps only raw and target).
            "plan": None if result.raw is None else math.ceil(result.raw - dp._EPS),
            "ceiling": result.ceiling,
            "capped": result.capped,
            "target": _f(result.target),
            "stock_on_day": stock,
            "open_po_on_day": open_po,
            "held": result.held,
            "stock_rebuilt_negative": negative,
            "stock_type_moves_after": type_moves,
            "workings_json": json.dumps(workings),
            "suggested": result.suggested,
            "advisory": result.advisory,
            "counts_saving": result.counts_saving,
            "difference": difference,
            "saving_quantity": saving_qty,
            "unit_price": price.price,
            "price_note": price.note,
            "saving_value": value_saved(saving_qty, price),
            "currency": price.currency,
            "outcome": outcome,
            "reason": result.reason,
            "capture_kind": CAPTURE_REBUILT,
            "rule_version": rule_version(level, history_months),
        }
    )
