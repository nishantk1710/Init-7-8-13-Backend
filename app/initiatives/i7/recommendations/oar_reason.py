"""The "Move from OAR to Min-Max ordering" reason, in plain words, built from the numbers the row already carries.

DETERMINISTIC: every sentence is a template filled from the recommendation and its calculation trace; nothing here asks a model
anything. An AI may afterwards smooth the wording (``rationale``), but only if it adds no number and no fact (:func:`smoothing_is_safe`).
The text is for an inventory controller: no formulas and no statistics words.

Four short parts, one per line:

1. why the part can move to Min-Max (the trigger: how often it is used, or its criticality);
2. why this reorder point (lead time, how often and how much is needed, an unusually large month, and what it covers in "out of 10");
3. why this maximum (the reorder point plus normal usage, or one usual order);
4. what to check, only when something calls for it.

**Similar materials are mentioned only when the row was sized by ``similarity``.** An own-usage row never says so.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:  # pragma: no cover
    from app.initiatives.i7.recommendations.builder import BuiltRecommendation

SIMILARITY = "similarity"

TECHNICAL_WORDS = ("λ", "lambda", "quantile", "poisson", "compound", "z-factor", "z factor", "formula", "standard deviation", "variance")
"""Words the reason must never contain."""

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def trace_of(built: "BuiltRecommendation") -> dict[str, str]:
    """The calculation trace as a dict (a repeated key keeps its last value)."""
    return {str(key): str(value) for key, value in (built.calculation_trace or ())}


def dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def number(value: Any) -> str:
    """A figure the way a person says it: whole when it is 10 or more, else one decimal, never a trailing ``.0``."""
    d = dec(value)
    if d is None:
        return "?"
    if abs(d) >= 10:
        return f"{d.quantize(Decimal(1)):,}"
    text = f"{d.quantize(Decimal('0.1'))}"
    return text[:-2] if text.endswith(".0") else text


def money(value: Decimal) -> str:
    return f"{value.quantize(Decimal(1)):,}"


def month_label(text: str | None) -> str | None:
    """``2025-08`` or ``2025-08-01`` as ``Aug 2025``."""
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m"):
        try:
            return datetime.strptime(text, fmt).strftime("%b %Y")
        except ValueError:
            continue
    return None


def every_phrase(interval_months: Any) -> str:
    """How often it is needed, in words: ``almost every month``, ``about every 3 months``."""
    d = dec(interval_months)
    if d is None or d <= 0:
        return "now and then"
    if d <= Decimal("1.25"):
        return "almost every month"
    rounded = d.quantize(Decimal(1))
    shown = str(rounded) if abs(d - rounded) <= Decimal("0.25") else str(d.quantize(Decimal("0.1")))
    return f"about every {shown} months"


def out_of_ten(probability: Any) -> str | None:
    """``about 8.5 out of 10 cases`` from a probability between 0 and 1, to the nearest half; ``nearly every case`` at 95% and above."""
    p = dec(probability)
    if p is None or not Decimal(0) < p <= Decimal(1):
        return None
    if p >= Decimal("0.95"):
        return "nearly every case"
    halves = (p * 20).quantize(Decimal(1), rounding="ROUND_HALF_UP")
    shown = halves / 2
    return f"about {int(shown) if shown == shown.to_integral_value() else shown} out of 10 cases"


def _criticality_word(criticality: str | None) -> str | None:
    return criticality.strip().title() if criticality and criticality.strip() else None


def _part_why_it_can_move(built: "BuiltRecommendation") -> str:
    c = built.conversion
    if c is None:
        return "Whether this part can move to Min-Max ordering has not been worked out yet."
    uses, months, threshold = c.consumption_count_12m, c.consumption_count_months, c.consumption_count_threshold
    period = f"the last {months} months" if months else "the recent past"
    trigger = getattr(c.trigger, "value", str(c.trigger))
    word = _criticality_word(built.criticality)
    sentences: list[str] = []
    if getattr(c.eligibility, "value", str(c.eligibility)) == "ELIGIBLE":
        # Both must hold (usage AND criticality), so an eligible part states both.
        if uses is not None:
            needs = f" A part needs more than {threshold} uses in that time to qualify." if threshold is not None else ""
            sentences.append(f"This part is used often: {uses} times in {period}.{needs}")
        sentences.append(
            f"It is also marked {word}, which is a level that qualifies." if word
            else "Its criticality is also a level that qualifies."
        )
        if not sentences:
            sentences.append(c.detail)
        return " ".join(sentences)
    if uses is not None and threshold is not None:
        crit = f"marked {word}" if word else "not marked with a qualifying level"
        short = uses <= threshold
        if c.production_impact is False and short:
            why = f"it was used {uses} times in {period} (more than {threshold} are needed) and it is {crit}, which does not qualify"
        elif short:
            why = f"it was used only {uses} times in {period} (more than {threshold} are needed)"
        else:
            why = f"it is {crit}, which is not a level that qualifies, even though it was used {uses} times in {period}"
        return f"This part does not qualify for Min-Max ordering at the moment: it needs both enough use and a qualifying criticality level, and {why}."
    return c.detail


def _lead_time_days(built: "BuiltRecommendation", trace: Mapping[str, str]) -> str | None:
    days = dec(trace.get("lead_time_days")) or dec(built.lead_time_days)
    return number(days) if days is not None else None


def _coverage_sentence(built: "BuiltRecommendation", trace: Mapping[str, str]) -> str | None:
    cases = out_of_ten(trace.get("tail_probability") or trace.get("service_level"))
    rop = built.recommended_rop
    if rop is None or cases is None:
        return None
    return f"A reorder point of {number(rop)} should cover {cases} while waiting for a delivery."


def _peak_sentence(trace: Mapping[str, str]) -> str | None:
    if trace.get("peak_month_unusual") != "true":
        return None
    when = month_label(trace.get("peak_month"))
    where = f" in {when}" if when else ""
    return f"One month was unusually large ({number(trace.get('peak_month_qty'))} units{where})."


def _part_why_this_reorder_point(built: "BuiltRecommendation", trace: Mapping[str, str], method: str) -> str:
    rop = number(built.recommended_rop)
    if method == SIMILARITY:
        n = built.oar_neighbour_count
        sim = dec(built.oar_best_similarity)
        closest = f", the closest matching {int((sim * 100).quantize(Decimal(1)))}%" if sim is not None else ""
        lead = _lead_time_days(built, trace)
        lead_text = f" Lead time is {lead} days." if lead else ""
        return (
            f"Its own history is too short to work out a reorder point, so the reorder point of {rop} is taken from "
            f"{n if n is not None else 'a few'} similar materials{closest}.{lead_text}"
        )

    window = trace.get("usage_window_months")
    demand_months = trace.get("usage_demand_months")
    events = trace.get("usage_issue_events")
    path = trace.get("path", "")
    period = f"its last {window} months of use" if window else "its own use"
    parts: list[str] = []
    if path in ("COMPOUND_POISSON", "COMPOUND_POISSON_EXACT_TAIL"):
        needed = f"it was needed in {demand_months} of those months" if demand_months else "it is needed from time to time"
        issues = f" ({events} issues)" if events else ""
        size = f", about {number(trace.get('mu_nz'))} units at a time" if trace.get("mu_nz") else ""
        parts.append(f"We worked this out from {period}: {needed}{issues}, {every_phrase(trace.get('p_interval_months'))}{size}.")
    elif path == "NORMAL_APPROXIMATION":
        parts.append(f"We worked this out from {period}: its use is steady, about {number(trace.get('d_avg'))} units a month.")
    elif path == "LIGHTGBM_QUANTILE":
        parts.append(
            f"We worked this out from {period} and a model trained on many parts: it expects about "
            f"{number(trace.get('forecast_monthly'))} units a month."
        )
    else:  # a model forecast (SES or SBA)
        parts.append(
            f"We worked this out from {period} with a simple forecast: it expects about "
            f"{number(trace.get('forecast_monthly'))} units a month."
        )
    lead = _lead_time_days(built, trace)
    if lead:
        parts.append(f"Lead time is {lead} days.")
    for extra in (_peak_sentence(trace), _coverage_sentence(built, trace)):
        if extra:
            parts.append(extra)
    return " ".join(parts)


def _part_why_this_maximum(built: "BuiltRecommendation", trace: Mapping[str, str], method: str) -> str:
    maximum, rop = built.recommended_max_stock, built.recommended_rop
    if maximum is None or rop is None:
        return ""
    if method == SIMILARITY:
        return f"The maximum of {number(maximum)} is taken from the same similar materials."
    cycle, issue = dec(trace.get("order_cycle_term")), dec(trace.get("issue_size_term"))
    months = trace.get("order_cycle_months")
    if cycle is not None and issue is not None and issue > cycle:
        return (
            f"The maximum of {number(maximum)} is the reorder point plus one usual order ({number(issue)} units), "
            f"so it is not reordered too often."
        )
    if cycle is not None and months:
        return (
            f"The maximum of {number(maximum)} is the reorder point plus about {months} months of normal usage "
            f"({number(cycle)} units), so it is not reordered too often."
        )
    return f"The maximum of {number(maximum)} is the reorder point plus a normal order, so it is not reordered too often."


def _part_please_check(built: "BuiltRecommendation", trace: Mapping[str, str], method: str) -> str:
    notes: list[str] = []
    if method == SIMILARITY:
        grade = (built.confidence or "").strip().title()
        if grade in ("Low", "Medium"):
            notes.append(f"Confidence in this estimate is {grade.lower()}, because it rests on other parts' figures, not on this part's own use.")
        return " ".join(notes)
    flags = set(built.sizing_review_flags or ())
    if trace.get("peak_month_unusual") == "true":
        when = month_label(trace.get("peak_month"))
        notes.append(f"Please check whether the large month{f' in {when}' if when else ''} was a one-off: it is raising these numbers.")
    if any(flag.startswith("MAX_ABOVE_") for flag in flags):
        notes.append("The maximum is more than a year of this part's normal usage.")
    if "MODEL_DIVERGES_FROM_STATISTIC" in flags:
        other = trace.get("statistic_rop")
        extra = f" (a plain calculation from its use gives {number(other)})" if dec(other) is not None else ""
        notes.append(f"The forecast's reorder point is far from a plain calculation from its use{extra}: worth a second look.")
    return " ".join(notes)


def build_reason(built: "BuiltRecommendation") -> str:
    """The reason as plain text, one part per line. Empty parts are left out."""
    trace = trace_of(built)
    method = built.sizing_method_used or SIMILARITY
    parts = [
        _part_why_it_can_move(built),
        _part_why_this_reorder_point(built, trace, method),
        _part_why_this_maximum(built, trace, method),
        _part_please_check(built, trace, method),
    ]
    return "\n".join(part for part in parts if part)


def tied_up_sentence(unit_price: Any, current_rop: Any, recommended_rop: Any, currency: str | None) -> str | None:
    """``Stock value tied up: R 1,490,682.`` (or ``released``), from the same rule as the Working Capital Impact; ``None`` when it cannot be stated.

    Only a price in a currency the figure is stated in (ZAR, and NAD at 1:1) and above the placeholder floor counts, exactly as the Overview does.
    """
    from app.initiatives.i7.kpi_formulas.currency import TO_ZAR
    from app.shared.valuation_price import DEFAULT_TOKEN_MAX

    price, now, new = dec(unit_price), dec(current_rop), dec(recommended_rop)
    if price is None or now is None or new is None or price <= DEFAULT_TOKEN_MAX or currency not in TO_ZAR:
        return None
    change = price * (new - now) * TO_ZAR[currency]
    if change == 0:
        return "The stock value does not change."
    if change > 0:
        return f"Stock value tied up: R {money(change)}."
    return f"Stock value released: R {money(-change)}."


def numbers_in(text: str) -> set[str]:
    return {match.replace(",", "") for match in _NUMBER.findall(text)}


def smoothing_is_safe(draft: str, smoothed: str, method: str) -> bool:
    """Whether an AI rewording of ``draft`` may replace it: it adds no number the draft lacks, uses no technical word, and does not bring in similar
    materials unless the method is ``similarity``. (It checks numbers and words; a fact stated with no new number is for the prompt to forbid.)"""
    lowered = smoothed.lower()
    if any(word in lowered for word in TECHNICAL_WORDS):
        return False
    if method != SIMILARITY and "similar material" in lowered:
        return False
    return numbers_in(smoothed) <= numbers_in(draft)
