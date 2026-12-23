"""The OAR quantity suggestion sized by demand pattern (27-Nov-2026).

Behind ``I13_QTY_PATTERN_ENABLED`` (off). With it on, the request screen and
the conversation size an OAR suggestion by how the part is actually used,
instead of one rule for every part.

1. **History**: the last ``I13_QTY_PATTERN_HISTORY_MONTHS`` (24) full months
   of net goods issues from the I13 snapshot -- the Usage Pattern tab's series
   -- zero months included. They end at ``I13_QTY_PATTERN_LAST_MONTH`` when
   set (non-prod's extract ends in 2026-03, so its later months are empty, not
   quiet), else at the month before the snapshot's reference date.
2. **Pattern**, by I07's own rules and code (``features.statistics`` and
   ``features.classification``, the Syntetos-Boylan matrix with I07's policy
   cutoffs ADI 1.32 / CV² 0.49) after I07's history gate (5 issue months, 6
   months of history). Below the gate: not enough history.
3. **Quantity**: the plan for the window, **before** stock on hand and open PO
   (user review, Dec 2026). A reservation is met from stock and open PO first,
   so the suggestion is what the window needs, and the reason then says how
   much of it stock and open PO cover and how much would be a new PR, as
   "(Stock a + Open PO b) + New PR c = plan" (23 Dec 2026).

   Every type plans for the consumption window from the same history months,
   to the same safety level (90%), and never above one year's use (the
   history's monthly average x 12) -- 30-Nov-2026.

   - Smooth / Erratic: needs the consumption window. Average monthly use x
     window months, plus a buffer of z x the monthly standard deviation x
     sqrt(window months) (z = 1.28 at 90%, the normal quantile), rounded up.
     Erratic's wider spread gives it the bigger buffer.
   - Intermittent: needs the consumption window. Each month has an issue with
     chance p = issue months / history months; plan for the smallest number of
     issue months k whose binomial chance over the window reaches the safety
     level, times the mean issue-month size, rounded up.
   - Lumpy: the same k times the *median* size -- a guide for engineering
     review. No reason is asked against it and no saving is counted.
   - Not enough history: nothing suggested, and no reason asked.

The arithmetic matches the request screen's (``demand-pattern.ts``) step for
step, in floats, so the number the requester locks is the number submit checks.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from statistics import NormalDist, median, stdev
from typing import Any, Iterable, Sequence

#: The longest window sized, and the ceiling: never more than one year's use.
COVER_CEILING_MONTHS = 12

SMOOTH, ERRATIC, INTERMITTENT, LUMPY, UNCLASSIFIED = "SMOOTH", "ERRATIC", "INTERMITTENT", "LUMPY", "UNCLASSIFIED"

LABELS = {
    SMOOTH: "Smooth",
    ERRATIC: "Erratic",
    INTERMITTENT: "Intermittent",
    LUMPY: "Lumpy",
    UNCLASSIFIED: "Not enough history",
}

AVERAGE, ISSUE_MONTHS, ADVISORY, NONE = "average", "issue-months", "advisory", "none"

_EPS = 1e-9


@dataclass(frozen=True)
class MonthIssue:
    month: str
    """``YYYY-MM``."""
    quantity: float


def _month_index(month: str) -> int | None:
    try:
        year, number = month.split("-")
        return int(year) * 12 + int(number) - 1
    except (ValueError, AttributeError):
        return None


def _month_name(index: int) -> str:
    return f"{index // 12}-{index % 12 + 1:02d}"


def last_full_month(reference: date) -> str:
    """The month before ``reference``'s: the last one the data can have whole."""
    return _month_name(reference.year * 12 + reference.month - 2)


def history_window(
    months: Iterable[tuple[str, Decimal | float]], last_month: str, n: int
) -> list[MonthIssue]:
    """The ``n`` months up to ``last_month`` with their net issues (0 when none)."""
    end = _month_index(last_month)
    if end is None:
        return []
    by_month: dict[str, float] = {}
    for month, quantity in months:
        by_month[month] = float(quantity or 0)
    return [
        MonthIssue(_month_name(i), max(0.0, by_month.get(_month_name(i), 0.0)))
        for i in range(end - n + 1, end + 1)
    ]


@dataclass(frozen=True)
class Classification:
    pattern: str
    months: int
    issue_months: int
    sizes: tuple[float, ...]
    adi: float | None = None
    mean_size: float | None = None
    sd_size: float | None = None
    cv2: float | None = None


def classify(series: Sequence[float]) -> Classification:
    """I07's history gate and Syntetos-Boylan matrix over one monthly series."""
    from app.initiatives.i7.contracts import DemandPattern
    from app.initiatives.i7.features.classification import classify_demand
    from app.initiatives.i7.features.statistics import (
        average_demand_interval,
        squared_coefficient_of_variation,
    )
    from app.initiatives.i7.policy import ClassificationPolicy, HistoryGatePolicy

    gate = HistoryGatePolicy()
    sizes = tuple(v for v in series if v > 0)
    base: dict[str, Any] = {"months": len(series), "issue_months": len(sizes), "sizes": sizes}
    if len(sizes) < gate.minimum_non_zero_periods or len(series) < gate.minimum_history_months:
        return Classification(pattern=UNCLASSIFIED, **base)

    adi = average_demand_interval(len(series), len(sizes)).value
    cv2 = squared_coefficient_of_variation([Decimal(str(v)) for v in sizes]).value
    pattern = classify_demand(adi, cv2, ClassificationPolicy())
    mean_size = sum(sizes) / len(sizes)
    sd_size = stdev(sizes)
    if pattern is DemandPattern.UNCLASSIFIED:  # pragma: no cover -- both statistics exist past the gate
        return Classification(pattern=UNCLASSIFIED, **base)
    return Classification(
        pattern=pattern.value,
        adi=len(series) / len(sizes),
        mean_size=mean_size,
        sd_size=sd_size,
        cv2=(sd_size / mean_size) ** 2,
        **base,
    )


@dataclass(frozen=True)
class MonthTableRow:
    issue_months: int
    chance: float
    cumulative: float


def month_table(p: float, window: int) -> list[MonthTableRow]:
    """The chance of 0..window issue months in the window, each month an issue with chance ``p``."""
    rows: list[MonthTableRow] = []
    cumulative = 0.0
    for k in range(window + 1):
        chance = math.comb(window, k) * p**k * (1 - p) ** (window - k)
        cumulative += chance
        rows.append(MonthTableRow(k, chance, cumulative))
    return rows


def plan_months(table: Sequence[MonthTableRow], level: float) -> int:
    """The smallest number of issue months whose cumulative chance reaches ``level``."""
    for row in table:
        if row.cumulative >= level - 1e-12:
            return row.issue_months
    return table[-1].issue_months


def window_months(start: date | None, end: date | None) -> int | None:
    """Whole months from start to end, rounded up, between 1 and the ceiling.
    ``None`` without both dates or with the end not after the start."""
    if start is None or end is None or end <= start:
        return None
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day > start.day:
        months += 1
    return max(1, min(COVER_CEILING_MONTHS, months))


@dataclass(frozen=True)
class PatternResult:
    classification: Classification
    series: tuple[MonthIssue, ...]
    monthly_use: float
    """The average over every history month (24), the basis of the one-year ceiling."""
    held: float
    """Stock on hand + open PO. Not taken off the suggestion (Dec 2026): the
    reason says how much of the plan it covers."""
    method: str
    needs_window: bool
    window_months: int | None
    level: float
    suggested: int | None
    """The plan for the window, before stock and open PO -- the number the
    screen shows; "Use N" locks the smaller of it and the quantity needed. A
    Lumpy guide too."""
    advisory: bool
    reason: str
    chance: float | None = None
    plan_months: int | None = None
    typical_size: float | None = None
    largest_month: float | None = None
    raw: float | None = None
    ceiling: int | None = None
    capped: bool = False
    target: float | None = None
    table: tuple[MonthTableRow, ...] = field(default=())
    spread: float | None = None
    """Smooth / Erratic: the sample standard deviation of the monthly issues."""
    buffer: float | None = None
    """Smooth / Erratic: z x spread x sqrt(window months)."""

    @property
    def pattern(self) -> str:
        return self.classification.pattern

    @property
    def counts_saving(self) -> bool:
        """Whether a saving is measured against this number: never a guide."""
        return self.suggested is not None and not self.advisory

    @property
    def reason_required(self) -> bool:
        """Whether a quantity other than the suggestion needs a reason: not
        against a guide, nor where nothing could be suggested."""
        return self.method in (AVERAGE, ISSUE_MONTHS) and self.suggested is not None


def _fmt(value: float, digits: int = 2) -> str:
    """Rounded half up on the float's exact value, as JavaScript's toFixed
    rounds (format() goes half to even: 3.125 -> 3.12, the screen 3.13)."""
    if float(value).is_integer():
        return str(int(value))
    text = str(Decimal(float(value)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))
    return text.rstrip("0").rstrip(".") if "." in text else text


def z_score(level: float) -> float:
    """The normal quantile for ``level`` (1.2816 at 90%): Wichura's AS241,
    which the screen ports line for line."""
    return NormalDist().inv_cdf(level)


def _pct(value: float) -> str:
    """Rounded half up, as the screen rounds (Python's round() goes to even)."""
    return f"{math.floor(value * 100 + 0.5 + _EPS)}%"


def _pct_down(value: float) -> str:
    """A chance of being enough, never rounded up past what it is."""
    return f"{math.floor(value * 100 + _EPS)}%"


_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _month_label(month: str) -> str:
    """``2024-04`` -> ``Apr 2024``."""
    index = _month_index(month)
    return month if index is None else f"{_MONTH_ABBR[index % 12]} {index // 12}"


def _history_label(series: Sequence[MonthIssue]) -> str:
    """``Last 24 months (Apr 2024 – Mar 2026)``: the months the suggestion reads."""
    if not series:
        return "Last 0 months"
    return f"Last {len(series)} months ({_month_label(series[0].month)} – {_month_label(series[-1].month)})"


def _months(n: int) -> str:
    return "month" if n == 1 else "months"


def _cover(plan: int, stock: float, open_po: float, *, guide: bool = False) -> str:
    """The suggestion's last sentences: the plan is before stock and open PO,
    then how it would be met, as "(Stock a + Open PO b) + New PR c = plan"
    (user review, Dec 2026). ``a`` and ``b`` are what the plan takes -- stock
    first, then open PO -- so the line always adds up."""
    label = "Guide" if guide else "Suggested"
    head = f"{label} {plan}: the plan for your window, before stock and open PO."
    from_stock = min(stock, float(plan))
    from_po = min(open_po, float(plan) - from_stock)
    pr = max(float(plan) - from_stock - from_po, 0.0)
    return f"{head} {_split(from_stock, from_po, pr, plan)}."


def _split(from_stock: float, from_po: float, new_pr: float, total: float) -> str:
    """ "(Stock a + Open PO b) + New PR c = total" -- one wording everywhere."""
    return (
        f"(Stock {_fmt(from_stock)} + Open PO {_fmt(from_po)}) + New PR {_fmt(new_pr)} = {_fmt(total)}"
    )


def suggest(
    series: Sequence[MonthIssue],
    *,
    stock_on_hand: Decimal | float | None,
    open_po_quantity: Decimal | float | None,
    window_start: date | None,
    window_end: date | None,
    level: float,
) -> PatternResult:
    """The suggestion for one material, sized by its demand pattern."""
    values = [m.quantity for m in series]
    classification = classify(values)
    monthly_use = sum(values) / len(values) if values else 0.0
    ceiling = math.floor(monthly_use * COVER_CEILING_MONTHS + _EPS)
    stock = max(0.0, float(stock_on_hand or 0))
    open_po = max(0.0, float(open_po_quantity or 0))
    held = stock + open_po
    w = window_months(window_start, window_end)
    base: dict[str, Any] = {
        "classification": classification,
        "series": tuple(series),
        "monthly_use": monthly_use,
        "held": held,
        "window_months": w,
        "level": level,
    }
    pattern, n, months = classification.pattern, classification.issue_months, classification.months
    history = _history_label(series)

    if pattern == UNCLASSIFIED:
        return PatternResult(
            **base, method=NONE, needs_window=False, suggested=None, advisory=False,
            reason=(
                f"{history}: "
                + ("not used at all" if n == 0 else f"used in only {n} {_months(n)}")
                + ". At least 5 are needed to see a pattern, so no quantity is suggested."
            ),
        )

    if w is None:
        method = AVERAGE if pattern in (SMOOTH, ERRATIC) else ADVISORY if pattern == LUMPY else ISSUE_MONTHS
        return PatternResult(
            **base, method=method, needs_window=True,
            suggested=None, advisory=pattern == LUMPY,
            reason="Enter the consumption window: the suggestion depends on how many months it covers.",
        )

    if pattern in (SMOOTH, ERRATIC):
        spread = stdev(values) if len(values) > 1 else 0.0
        expected = monthly_use * w
        buffer = z_score(level) * spread * math.sqrt(w)
        raw = expected + buffer
        plan = math.ceil(raw - _EPS)
        capped = plan > ceiling
        target = ceiling if capped else plan
        suggested = target
        return PatternResult(
            **base, method=AVERAGE, needs_window=False, suggested=suggested, advisory=False,
            raw=raw, ceiling=ceiling, capped=capped, target=target, spread=spread, buffer=buffer,
            reason=(
                f"{history}: {'used steadily' if pattern == SMOOTH else 'used most months, amounts vary'}, "
                f"{_fmt(monthly_use)} a month on average. For your {w}-month window: "
                f"{_fmt(monthly_use)} × {w} = {_fmt(expected, 1)}"
                + (f", plus {_fmt(buffer, 1)} in case use runs higher" if buffer > _EPS else "")
                + f" ≈ {plan} (about a {_pct(level)} chance of being enough)"
                + (f", held to one year's use ({ceiling})" if capped else "")
                + ". " + _cover(target, stock, open_po)
            ),
        )

    chance = n / months
    table = tuple(month_table(chance, w))
    k = plan_months(table, level)

    if pattern == INTERMITTENT:
        typical = classification.mean_size or 0.0
        raw = k * typical
        plan = math.ceil(raw - _EPS)
        capped = plan > ceiling
        target = ceiling if capped else plan
        suggested = target
        return PatternResult(
            **base, method=ISSUE_MONTHS, needs_window=False, suggested=suggested,
            advisory=False, chance=chance, plan_months=k, typical_size=typical, raw=raw, ceiling=ceiling,
            capped=capped, target=target, table=table,
            reason=(
                f"{history}: used in {n} of {months} months (a {_pct(chance)} chance in any month), "
                f"about {_fmt(typical, 1)} each time. For your {w}-month window, planning for {k} {_months(k)} "
                f"of use has a {_pct_down(table[k].cumulative)} chance of being enough ({_pct(level)} needed): "
                f"{k} × {_fmt(typical, 1)} ≈ {plan}"
                + (f", held to one year's use ({ceiling})" if capped else "")
                + ". " + _cover(target, stock, open_po)
            ),
        )

    typical = float(median(classification.sizes))
    largest = max(classification.sizes)
    raw = k * typical
    target = math.ceil(raw - _EPS)
    suggested = target
    return PatternResult(
        **base, method=ADVISORY, needs_window=False, suggested=suggested,
        advisory=True, chance=chance, plan_months=k, typical_size=typical, largest_month=largest, raw=raw,
        target=target, table=table,
        reason=(
            f"{history}: used in {n} of {months} months (a {_pct(chance)} chance in any month), usually "
            f"{_fmt(typical)} at a time but up to {_fmt(largest)} in a month, so amounts are hard to predict. "
            f"Rough guide for your {w}-month window: {k} {_months(k)} of use "
            f"({_pct_down(table[k].cumulative)} chance of being enough) × {_fmt(typical)} = {target}. "
            + _cover(target, stock, open_po, guide=True)
        ),
    )


@dataclass(frozen=True)
class PatternHistory:
    """One material's months, as the assessment carries them."""

    series: tuple[MonthIssue, ...]
    last_month: str


def history_from_snapshot(snapshot: Any, material: str, plant: str, *, last_month: str | None, months: int) -> PatternHistory:
    """The material's last ``months`` full months of issues from the serving
    snapshot -- the SQL store (``usage_for``) or the in-memory one
    (``monthly_consumption``). A material with no movement gets all zeros."""
    usage_for = getattr(snapshot, "usage_for", None)
    if callable(usage_for):
        row = usage_for(material, plant)
        monthly = row[1] if row else ()
    else:
        monthly = (getattr(snapshot, "monthly_consumption", None) or {}).get((material, plant), ())
    end = (last_month or "").strip() or last_full_month(snapshot.reference_date)
    pairs = [(m.month, m.issued_quantity) for m in monthly]
    return PatternHistory(series=tuple(history_window(pairs, end, months)), last_month=end)


def as_payload(series: Sequence[MonthIssue], last_month: str, level: float) -> dict[str, Any]:
    """What the request preview sends: the history the screen sizes from, so
    it can recalculate as the window changes without asking again."""
    values = [m.quantity for m in series]
    c = classify(values)
    return {
        "pattern": c.pattern,
        "lastMonth": last_month,
        "serviceLevel": level,
        "series": [{"month": m.month, "quantity": m.quantity} for m in series],
    }


def parse_date(value: str | date | None) -> date | None:
    if value is None or isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None
