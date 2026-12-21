"""Suggested values, with evidence, for the settings the design marks NEEDS SIGN-OFF.

Every suggestion is the output of a stated rule applied to numbers shown beside it, so a reader can disagree with the rule
and re-read the evidence. Nothing here changes a setting: the business decides.

* ``exact_tail_below_events``  -- re-run ``oar_statistic`` with each candidate threshold, on the slow movers it can affect.
* ``ersda_shared_date_threshold`` -- the distribution of how many materials share one creation date (a mass load).
* history tiers: ``minimum_history_months`` (re-run with shorter fit windows) and ``minimum_non_zero_periods``
  (coverage by the number of months with demand).
* ``order_cycle_months`` -- re-run ``oar_statistic`` with each candidate (Max changes; ROP does not).

The backtest is one year of replay on whatever materials have 24 months of history: a suggestion is a starting point for the
business to confirm, never a result. The rules' tolerances are command-line options.

**Minimum evidence.** A candidate is only considered when it rests on at least ``min_evidence`` measured replenishment cycles (or, for
the order-cycle rule, sized materials); with less the report says "not enough evidence" instead of suggesting a value.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from statistics import quantiles
from typing import Any, Sequence

from app.initiatives.i7.oar_report.backtest import (
    FIT_MONTHS,
    Case,
    Outcome,
    _aggregate,
    fit_context,
    run_backtest,
)

TAIL_CANDIDATES = (0.5, 1.0, 1.5, 2.0, 3.0)
ERSDA_CANDIDATES = (25, 50, 100, 200, 500)
MONTHS_CANDIDATES = (3, 6, 9, 12)
DEMAND_MONTHS_CANDIDATES = (1, 2, 3, 4, 5, 6, 8)
CYCLE_CANDIDATES = (1, 2, 3, 4, 5, 6)
MIN_EVIDENCE = 30


@dataclass(frozen=True)
class Suggestion:
    setting: str
    current: Any
    suggested: Any
    rule: str
    note: str = ""


def _only(run, label: str) -> list[Outcome]:
    return [o for o in run.outcomes if o.method == label and o.is_sized]


def _row(value_name: str, value: Any, outcomes: Sequence[Outcome], not_sized: int = 0) -> dict[str, Any]:
    return {value_name: value, **_aggregate(outcomes, not_sized)}


# --- exact_tail_below_events -----------------------------------------------------------------------------------------------


def expected_events(case: Case, context, days_per_month: float) -> float | None:
    """Demand events expected in the lead time: the quantity the tail threshold is compared with."""
    if context.demand_months is None or not context.window_months or case.lead_time_days is None:
        return None
    return float(case.lead_time_days) / days_per_month * context.demand_months / context.window_months


def calibrate_tail(cases: Sequence[Case], policy, granularity: str, tolerance: float, candidates=TAIL_CANDIDATES, min_evidence: int = MIN_EVIDENCE):
    """Re-run ``oar_statistic`` for each candidate threshold on the cases that threshold can matter for."""
    max_candidate = max(candidates)
    affected = [c for c in cases if (e := expected_events(c, fit_context(c, policy), float(policy.lead_time.days_per_month))) is not None and 0 < e < max_candidate]
    rows = []
    for value in candidates:
        variant = policy.model_copy(update={"oar_sizing": policy.oar_sizing.model_copy(update={"exact_tail_below_events": value})})
        run = run_backtest(affected, variant, granularity, labels=("oar_statistic",))
        sized = _only(run, "oar_statistic")
        rows.append(_row("exact_tail_below_events", value, sized, len(run.outcomes) - len(sized)))
    return rows, _pick_tail(rows, tolerance, policy.oar_sizing.exact_tail_below_events, min_evidence), len(affected)


def _pick_tail(rows, tolerance: float, current, min_evidence: int = MIN_EVIDENCE) -> Suggestion:
    rule = (
        f"the smallest average stock among the candidates whose cycle coverage is within {tolerance:.0%} of the best coverage "
        "(coverage is what the ROP promises; stock is what it costs)"
    )
    usable = [r for r in rows if r["cycle_coverage"] is not None and r["cycles_measured"] >= min_evidence]
    if not usable:
        return Suggestion("exact_tail_below_events", current, None, rule, f"fewer than {min_evidence} measured lead-time cycles on the slow movers")
    best = max(r["cycle_coverage"] for r in usable)
    ok = [r for r in usable if r["cycle_coverage"] >= best - tolerance]
    pick = min(ok, key=lambda r: (r["average_stock_units"], r["exact_tail_below_events"]))
    return Suggestion("exact_tail_below_events", current, pick["exact_tail_below_events"], rule)


# --- ersda_shared_date_threshold -------------------------------------------------------------------------------------------


def ersda_evidence(counts: dict[date, int], current: int, candidates=ERSDA_CANDIDATES):
    """``counts`` is the number of DIFFERENT materials created on each date. Returns (top dates, per-candidate rows, suggestion)."""
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    top = [{"creation_date": d.isoformat(), "materials": n} for d, n in ordered[:15]]
    per_candidate = []
    for value in candidates:
        dates = [d for d, n in counts.items() if n >= value]
        per_candidate.append(
            {
                "ersda_shared_date_threshold": value,
                "dates_treated_as_migration": len(dates),
                "materials_whose_creation_date_is_ignored": sum(counts[d] for d in dates),
            }
        )
    values = sorted(counts.values())
    rule = "the Tukey far-out fence on the number of materials per creation date (third quartile + 3 x interquartile range), rounded up to a multiple of 10"
    if len(values) < 4:
        return top, per_candidate, Suggestion("ersda_shared_date_threshold", current, None, rule, "fewer than 4 creation dates: no distribution to read")
    q1, _, q3 = quantiles(values, n=4, method="inclusive")
    fence = q3 + 3 * (q3 - q1)
    suggested = max(2, int(math.ceil(fence / 10.0) * 10))
    gap = _largest_gap(ordered)
    note = f"median {values[len(values) // 2]} materials per date, third quartile {q3:g}, fence {fence:g}." + (f" {gap}" if gap else "")
    return top, per_candidate, Suggestion("ersda_shared_date_threshold", current, suggested, rule, note)


def _largest_gap(ordered: Sequence[tuple[date, int]]) -> str:
    """The biggest drop between consecutive counts among the 20 busiest dates: a second opinion on where the batch loads end."""
    top = [n for _, n in ordered[:20]]
    best = None
    for hi, lo in zip(top, top[1:]):
        if lo > 0 and (best is None or hi / lo > best[0]):
            best = (hi / lo, hi, lo)
    if best is None or best[0] < 2:
        return ""
    return f"Second opinion: the biggest drop among the 20 busiest dates is {best[1]} -> {best[2]} materials."


# --- tier thresholds -------------------------------------------------------------------------------------------------------


def calibrate_history_months(cases: Sequence[Case], policy, granularity: str, tolerance: float, candidates=MONTHS_CANDIDATES, min_evidence: int = MIN_EVIDENCE):
    """Re-run ``oar_statistic`` fitting on only the last k months before the replay, with the gate's minimum set to k."""
    rows = []
    for k in candidates:
        gate = policy.history_gate.model_copy(update={"minimum_history_months": k})
        variant = policy.model_copy(update={"history_gate": gate})
        run = run_backtest(cases, variant, granularity, labels=("oar_statistic",), fit_months=k)
        sized = _only(run, "oar_statistic")
        rows.append(_row("fit_months", k, sized, len(run.outcomes) - len(sized)))
    return rows, _pick_months(rows, tolerance, policy.history_gate.minimum_history_months, min_evidence)


def _pick_months(rows, tolerance: float, current, min_evidence: int = MIN_EVIDENCE) -> Suggestion:
    rule = (
        f"the fewest months of history whose cycle coverage is within {tolerance:.0%} of what a full {FIT_MONTHS}-month fit achieves "
        "(fewer months size more materials but with a noisier estimate)"
    )
    full = next((r for r in rows if r["fit_months"] == FIT_MONTHS), None)
    if full is None or full["cycle_coverage"] is None or full["cycles_measured"] < min_evidence:
        return Suggestion("history_gate.minimum_history_months", current, None, rule, f"fewer than {min_evidence} measured cycles for the full fit")
    ok = [r for r in rows if r["cycle_coverage"] is not None and r["cycles_measured"] >= min_evidence and r["cycle_coverage"] >= full["cycle_coverage"] - tolerance]
    pick = min(ok, key=lambda r: r["fit_months"])
    return Suggestion("history_gate.minimum_history_months", current, pick["fit_months"], rule, f"this is the gate for the own-usage methods' TOO_NEW tier; candidates with under {min_evidence} measured cycles are not considered")


def calibrate_demand_months(cases: Sequence[Case], policy, granularity: str, tolerance: float, candidates=DEMAND_MONTHS_CANDIDATES, min_evidence: int = MIN_EVIDENCE):
    """``oar_statistic`` coverage of the materials that had at least m months with demand in the 12 fit months (one backtest, cut by m)."""
    run = run_backtest(cases, policy, granularity, labels=("oar_statistic",))
    sized = _only(run, "oar_statistic")
    demand_months = {(c.material, c.plant): fit_context(c, policy).demand_months or 0 for c in cases}
    rows = []
    for m in candidates:
        group = [o for o in sized if demand_months.get((o.material, o.plant), 0) >= m]
        rows.append(_row("minimum_non_zero_periods", m, group, 0))
    return rows, _pick_demand_months(rows, tolerance, policy.history_gate.minimum_non_zero_periods, min_evidence)


def _pick_demand_months(rows, tolerance: float, current, min_evidence: int = MIN_EVIDENCE) -> Suggestion:
    rule = (
        f"the fewest months with demand at which the materials sized still reach a cycle coverage within {tolerance:.0%} of the best "
        "across the candidates (below it the estimate rests on too few demand months to keep the promise)"
    )
    usable = [r for r in rows if r["cycle_coverage"] is not None and r["cycles_measured"] >= min_evidence]
    if not usable:
        return Suggestion("history_gate.minimum_non_zero_periods", current, None, rule, f"fewer than {min_evidence} measured cycles at any candidate")
    best = max(r["cycle_coverage"] for r in usable)
    pick = min((r for r in usable if r["cycle_coverage"] >= best - tolerance), key=lambda r: r["minimum_non_zero_periods"])
    return Suggestion("history_gate.minimum_non_zero_periods", current, pick["minimum_non_zero_periods"], rule, f"candidates with under {min_evidence} measured cycles are not considered")


# --- order_cycle_months ----------------------------------------------------------------------------------------------------


def calibrate_order_cycle(cases: Sequence[Case], policy, granularity: str, knee_gain: float, candidates=CYCLE_CANDIDATES, min_evidence: int = MIN_EVIDENCE):
    rows = []
    for value in candidates:
        variant = policy.model_copy(update={"oar_sizing": policy.oar_sizing.model_copy(update={"order_cycle_months": value})})
        run = run_backtest(cases, variant, granularity, labels=("oar_statistic",))
        sized = _only(run, "oar_statistic")
        rows.append(_row("order_cycle_months", value, sized, len(run.outcomes) - len(sized)))
    return rows, _pick_cycle(rows, knee_gain, policy.oar_sizing.order_cycle_months, min_evidence)


def _pick_cycle(rows, knee_gain: float, current, min_evidence: int = MIN_EVIDENCE) -> Suggestion:
    rule = (
        f"the first candidate after which one more month of cover adds less than {knee_gain:.1%} (absolute) to the fill rate: "
        "past it the extra Max buys little service"
    )
    usable = [r for r in rows if r["fill_rate"] is not None and r.get("cases_sized", min_evidence) >= min_evidence]
    if len(usable) < 2:
        return Suggestion("order_cycle_months", current, None, rule, f"fewer than {min_evidence} sized material-plants with a measured fill rate")
    for here, nxt in zip(usable, usable[1:]):
        if nxt["fill_rate"] - here["fill_rate"] < knee_gain:
            return Suggestion("order_cycle_months", current, here["order_cycle_months"], rule)
    return Suggestion("order_cycle_months", current, usable[-1]["order_cycle_months"], rule, "fill rate was still rising at the largest candidate")


def ersda_counts(session) -> dict[date, int]:
    """Materials per creation date (MARA.ERSDA), from the staged material table."""
    from sqlalchemy import func, select

    from app.models.i7_staging import StagedMaterial

    return {
        d: n
        for d, n in session.execute(
            select(StagedMaterial.created_on, func.count(func.distinct(StagedMaterial.sap_material_number)))
            .where(StagedMaterial.created_on.is_not(None))
            .group_by(StagedMaterial.created_on)
        )
    }
