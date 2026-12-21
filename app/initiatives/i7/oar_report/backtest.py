"""The backtest: size every method from months 1-12 of a material's own history, then replay months 13-24.

For every OAR material-plant with a full 24-month effective window:

1. **Fit** -- the ``oar_*`` own-usage statistics are rebuilt from months 1-12 only (the same functions the feature build
   uses, :mod:`app.initiatives.i7.features.oar_window`), so a sizer sees exactly what it would have seen a year ago.
2. **Size** -- ``similarity``, ``oar_statistic``, ``oar_model`` forced to SES, forced to SBA, and ``oar_model`` on ``auto`` (with LightGBM
   switched off), and ``lightgbm`` WHEN a backtest-only artifact exists for month 12.
   A production artifact is trained on every month, so replaying months 13-24 with it would be in-sample and it is never used here. The backtest
   uses the artifact saved by ``python -m app.initiatives.i7.oar_lightgbm train --train-until <month 12>``: it has seen nothing after that month, so
   months 13-24 are out of sample for it as for every other method. Its gate is bypassed here (the backtest is what measures it); its own saved verdict
   is printed beside the results.
3. **Replay** -- months 13-24 as a stock simulation (:mod:`.simulation`) with the ACTUAL issues (single issue lines when
   staged, else the monthly quantity spread evenly over the month) and the material's lead time, by day or by week.

What this can and cannot say (printed in every report):

* ``similarity`` is replayed from the donor result STORED by the latest similarity run. Donor values are the donors' CURRENT
  SAP settings, not what they were a year ago, so its numbers are not as-of month 12. Read its row as "what the current
  recommendation would have done", not as a clean out-of-sample test.
* The lead time, its spread and the price are today's (a lead time is not versioned), for every method alike.
* With no staged issue lines for a material the within-month timing is unknown and an even spread is a smoother demand than
  the real one, which flatters every method.
* One year of replay is a small sample for a slow mover: a "no stockout" may simply be a year with no demand.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Iterable, Sequence

from app.initiatives.i7.contracts import ConsumptionObservation, ConsumptionSeries, MaterialIdentity, MaterialPlantKey, PlantIdentity
from app.initiatives.i7.features import oar_window
from app.initiatives.i7.features.classification import assess_history
from app.initiatives.i7.features.statistics import demand_statistics
from app.initiatives.i7.inventory import service_level as service_level_module
from app.initiatives.i7.oar.sizing import MaterialContext, SizingStatus, sizer_for
from app.initiatives.i7.oar.sizing.common import criticality_tier
from app.initiatives.i7.oar_report.simulation import SimulationResult, simulate

TOTAL_MONTHS = 24
FIT_MONTHS = 12
"""Months 1-12 fit, months 13-24 replay."""

GRANULARITIES = ("weekly", "daily")
DAYS_PER_PERIOD = {"daily": 1, "weekly": 7}

# (label, policy changes to ``oar_sizing``). ``similarity`` has no changes: it is read from the stored donor result.
BASE_METHODS: tuple[tuple[str, dict[str, Any] | None], ...] = (
    ("similarity", None),
    ("oar_statistic", {"method": "oar_statistic"}),
    ("ses", {"method": "oar_model", "model_type": "ses"}),
    ("sba", {"method": "oar_model", "model_type": "sba"}),
    ("auto", {"method": "oar_model", "model_type": "auto"}),
)
LIGHTGBM_LABEL = "lightgbm"
METHODS = BASE_METHODS + ((LIGHTGBM_LABEL, {"method": "oar_model", "model_type": "lightgbm"}),)
METHOD_LABELS = tuple(label for label, _ in BASE_METHODS)
"""The methods every backtest runs. ``lightgbm`` is added when a backtest-only artifact for month 12 is supplied."""
OWN_MODELS = frozenset({"ses", "sba", "lightgbm"})
"""What ``answered_by`` says when a model (not a fallback to the statistic) produced the numbers."""


# --- A case -------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One OAR material-plant with 24 months of its own usage."""

    material: str
    plant: str
    criticality: str | None
    first_month: date
    """First day of month 1 of the 24."""
    series: tuple[Decimal, ...]
    """24 monthly net quantities, oldest first, zeros included."""
    issue_lines: tuple[tuple[date, float], ...]
    """Single net issues ``(posting date, size)`` over the 24 months; empty when none are staged."""
    lead_time_days: Decimal | None
    lead_time_source: str | None
    sigma_lead_time_days: Decimal | None
    unit_price: Decimal | None
    currency: str | None
    similarity_rop: int | None = None
    similarity_max: int | None = None


def add_months(first_of_month: date, months: int) -> date:
    index = first_of_month.year * 12 + first_of_month.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def month_starts(case: Case) -> list[date]:
    return [add_months(case.first_month, i) for i in range(TOTAL_MONTHS)]


def _days_in(month_start: date) -> int:
    return (add_months(month_start, 1) - month_start).days


# --- The demand to replay -------------------------------------------------------------------------------------------------


def daily_demand(
    months: Sequence[date], quantities: Sequence[float], lines: Sequence[tuple[date, float]]
) -> tuple[list[float], str]:
    """One number per calendar day over ``months`` and where it came from.

    A month with staged single issues puts each issue on its posting date. A month without any spreads its monthly
    quantity evenly over its days. The second return value is ``ISSUE_LINES``, ``MONTHLY_SPREAD`` or ``MIXED``.
    """
    by_day: dict[date, float] = defaultdict(float)
    for posted, size in lines:
        by_day[posted] += size
    line_months = {date(d.year, d.month, 1) for d in by_day}
    daily: list[float] = []
    used_lines = used_spread = False
    for start, quantity in zip(months, quantities):
        days = _days_in(start)
        if start in line_months:
            used_lines = True
            daily.extend(by_day.get(start + timedelta(days=i), 0.0) for i in range(days))
        else:
            used_spread = used_spread or quantity > 0
            daily.extend(float(quantity) / days for _ in range(days))
    source = "MIXED" if used_lines and used_spread else "ISSUE_LINES" if used_lines else "MONTHLY_SPREAD"
    return daily, source


def bucket(daily: Sequence[float], days_per_period: int) -> list[float]:
    """Sum consecutive blocks of ``days_per_period`` days; a short last block is kept."""
    return [sum(daily[i : i + days_per_period]) for i in range(0, len(daily), days_per_period)]


def lead_periods(lead_time_days: Decimal | float, granularity: str) -> int:
    """The lead time in whole periods, rounded up, at least 1."""
    return max(1, math.ceil(float(lead_time_days) / DAYS_PER_PERIOD[granularity]))


# --- The fit ---------------------------------------------------------------------------------------------------------------


def _lead_time(case: Case) -> oar_window.OarLeadTime:
    try:
        source = oar_window.LeadTimeSource(case.lead_time_source)
    except ValueError:
        source = oar_window.LeadTimeSource.NONE
    return oar_window.OarLeadTime(case.lead_time_days, source, case.sigma_lead_time_days)


def fit_context(case: Case, policy, fit_months: int = FIT_MONTHS, lightgbm: Any = None) -> MaterialContext:
    """The context a sizer would have had at the end of month ``FIT_MONTHS``, reading the last ``fit_months`` months of the fit span.

    Built with the feature build's own functions. Two inputs are approximations, and the report says so: with no staged issue
    lines the number of issue events is taken to be the number of months with demand, and the lead time is today's.
    """
    first = FIT_MONTHS - fit_months
    months = month_starts(case)[first:FIT_MONTHS]
    values = case.series[first:FIT_MONTHS]
    key = MaterialPlantKey(material=MaterialIdentity(sap_material_number=case.material), plant=PlantIdentity(sap_plant_code=case.plant))
    series = ConsumptionSeries(key=key, observations=tuple(ConsumptionObservation(period=m, quantity=q) for m, q in zip(months, values)))
    window = oar_window.EffectiveWindow(months[0], months[-1], fit_months, oar_window.AgeSource.ASSUMED)
    end = add_months(months[-1], 1)
    sizes = [size for posted, size in case.issue_lines if months[0] <= posted < end]
    statistics = demand_statistics(series)
    events = len(sizes) if sizes else statistics.non_zero_periods
    history = assess_history(statistics, policy.history_gate, policy.confidence)
    columns = oar_window.oar_columns(
        window=window,
        series=series,
        net_issue_events=events,
        single_issue_sizes=sizes or None,
        history_status=history.status.value,
        lead_time=_lead_time(case),
        gate=policy.history_gate,
        classification=policy.classification,
    )
    row = SimpleNamespace(
        sap_material_number=case.material, sap_plant_code=case.plant, criticality=case.criticality,
        history_status=history.status.value, unit_price=case.unit_price, **columns,
    )
    return MaterialContext.from_feature(row, monthly_qty=tuple(Decimal(v) for v in values), lightgbm=lightgbm)


# --- Sizing ---------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Sized:
    status: str
    rop: int | None = None
    max_stock: int | None = None
    answered_by: str | None = None
    fallback_reason: str | None = None
    blocking_reason: str | None = None
    flags: tuple[str, ...] = ()


def policy_for(policy, changes: dict[str, Any] | None):
    sizing = policy.oar_sizing.model_copy(update={"lightgbm_enabled": False, **(changes or {})})
    return policy.model_copy(update={"oar_sizing": sizing})


def size_case(case: Case, label: str, policy, context: MaterialContext) -> Sized:
    """What method ``label`` would have recommended for ``case`` from ``context``."""
    changes = dict(METHODS)[label]
    if label == LIGHTGBM_LABEL and context.lightgbm is None:
        return Sized("NOT_SIZED", answered_by=LIGHTGBM_LABEL, blocking_reason="NO_BACKTEST_ARTIFACT")
    if changes is None:  # similarity: the stored donor result
        if case.similarity_rop is None or case.similarity_max is None:
            return Sized("NOT_SIZED", answered_by="similarity", blocking_reason="NO_SIMILARITY_RESULT")
        return Sized("SIZED", case.similarity_rop, case.similarity_max, "similarity")
    variant = policy_for(policy, changes)
    result = sizer_for(changes["method"]).size(context, variant)
    if result.status is not SizingStatus.SIZED:
        return Sized(
            result.status.value, answered_by=result.method_used, fallback_reason=result.fallback_reason,
            blocking_reason=result.blocking_reason or result.action, flags=result.review_flags,
        )
    answered = result.model_type if result.method_used == "oar_model" and result.model_type else result.method_used
    return Sized("SIZED", result.rop, result.max_stock, answered, result.fallback_reason, None, result.review_flags)


def target_service_level(case: Case, policy) -> float | None:
    level = service_level_module.resolve(policy.service_level, criticality_tier(case.criticality), None)
    return float(level.service_level) if level.service_level is not None and level.z_factor is not None else None


def price_in_zar(case: Case) -> Decimal | None:
    """The unit price in ZAR when it is valid, as the Working Capital Impact reads it; ``None`` otherwise (never guessed)."""
    from app.initiatives.i7.kpi_formulas.currency import TO_ZAR
    from app.shared.valuation_price import DEFAULT_TOKEN_MAX

    if case.unit_price is None or case.unit_price <= DEFAULT_TOKEN_MAX or case.currency not in TO_ZAR:
        return None
    return case.unit_price * TO_ZAR[case.currency]


# --- One case, every method ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    material: str
    plant: str
    method: str
    pattern: str
    criticality: str
    history_tier: str
    sized: Sized
    target: float | None
    demand_source: str
    simulation: SimulationResult | None
    working_capital_zar: float | None
    """Average stock x price, in ZAR; ``None`` when unpriced (or not sized)."""

    @property
    def is_sized(self) -> bool:
        return self.sized.status == "SIZED"


def replay_demand(case: Case, granularity: str) -> tuple[list[float], str]:
    months = month_starts(case)[FIT_MONTHS:]
    lines = [(d, s) for d, s in case.issue_lines if d >= months[0]]
    daily, source = daily_demand(months, [float(q) for q in case.series[FIT_MONTHS:]], lines)
    return bucket(daily, DAYS_PER_PERIOD[granularity]), source


def run_case(
    case: Case, policy, granularity: str, labels: Sequence[str] = METHOD_LABELS, fit_months: int = FIT_MONTHS, lightgbm: Any = None
) -> list[Outcome]:
    """Every method in ``labels`` for one case. A case with no lead time cannot be replayed and is not run (the caller counts it)."""
    context = fit_context(case, policy, fit_months, lightgbm)
    demand, source = replay_demand(case, granularity)
    periods = lead_periods(case.lead_time_days, granularity)
    price = price_in_zar(case)
    target = target_service_level(case, policy)
    outcomes: list[Outcome] = []
    for label in labels:
        sized = size_case(case, label, policy, context)
        simulation = wc = None
        if sized.status == "SIZED":
            simulation = simulate(demand, sized.rop, sized.max_stock, periods)
            wc = float(price) * simulation.average_stock if price is not None else None
        outcomes.append(
            Outcome(
                case.material, case.plant, label, context.demand_pattern or "UNKNOWN", case.criticality or "UNKNOWN",
                context.history_tier or "UNKNOWN", sized, target, source, simulation, wc,
            )
        )
    return outcomes


# --- The whole run --------------------------------------------------------------------------------------------------------


@dataclass
class BacktestRun:
    granularity: str
    outcomes: list[Outcome] = field(default_factory=list)
    cases_run: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    labels: tuple[str, ...] = METHOD_LABELS
    lightgbm_note: str | None = None
    """What the report says about LightGBM: included (which artifact, trained through which month) or why it is not."""


def fit_end_month(first_month: date) -> date:
    """Month 12 of a backtest window starting at ``first_month``: the month a backtest-only artifact must have been trained through."""
    return add_months(first_month, FIT_MONTHS - 1)


def run_backtest(
    cases: Iterable[Case], policy, granularity: str = "weekly", labels: Sequence[str] = METHOD_LABELS, fit_months: int = FIT_MONTHS,
    lightgbm: Any = None,
) -> BacktestRun:
    """Every case under every method. ``lightgbm`` is a backtest-only artifact trained through month 12 (``OarArtifact``); with it, ``lightgbm`` joins the
    methods (unless ``labels`` already names it) and all of them are compared on the same months 13-24."""
    if granularity not in GRANULARITIES:
        raise ValueError(f"granularity must be one of {GRANULARITIES}")
    if lightgbm is not None and LIGHTGBM_LABEL not in labels:
        labels = (*labels, LIGHTGBM_LABEL)
    run = BacktestRun(granularity, labels=tuple(labels))
    for case in cases:
        if case.lead_time_days is None or case.lead_time_days <= 0:
            run.skipped["NO_LEAD_TIME"] = run.skipped.get("NO_LEAD_TIME", 0) + 1
            continue
        if len(case.series) != TOTAL_MONTHS:
            run.skipped["SERIES_NOT_24_MONTHS"] = run.skipped.get("SERIES_NOT_24_MONTHS", 0) + 1
            continue
        run.cases_run += 1
        run.outcomes.extend(run_case(case, policy, granularity, labels, fit_months, lightgbm))
    return run


# --- Summaries ------------------------------------------------------------------------------------------------------------

ALL = "ALL"
SCOPES = ("sized", "common")


def common_cases(outcomes: Sequence[Outcome], labels: Sequence[str]) -> set[tuple[str, str]]:
    """The cases every method in ``labels`` sized: the only fair basis for comparing methods."""
    sized_by: dict[tuple[str, str], set[str]] = defaultdict(set)
    for o in outcomes:
        if o.is_sized and o.method in labels:
            sized_by[(o.material, o.plant)].add(o.method)
    wanted = set(labels)
    return {key for key, methods in sized_by.items() if methods >= wanted}


def summarise(outcomes: Sequence[Outcome], labels: Sequence[str] = METHOD_LABELS) -> list[dict[str, Any]]:
    """Method x pattern x criticality, plus each method overall (``ALL``), on two bases:

    * ``sized`` -- every case a method sized (the methods differ in which cases that is);
    * ``common`` -- only the cases ALL the methods sized (like for like).
    """
    common = common_cases(outcomes, labels)
    rows: list[dict[str, Any]] = []
    for scope in SCOPES:
        groups: dict[tuple[str, str, str], list[Outcome]] = defaultdict(list)
        not_sized: dict[tuple[str, str, str], int] = defaultdict(int)
        for o in outcomes:
            keys = [(o.method, o.pattern, o.criticality), (o.method, ALL, o.criticality), (o.method, o.pattern, ALL), (o.method, ALL, ALL)]
            in_scope = scope == "sized" or (o.material, o.plant) in common
            for key in keys:
                if o.is_sized and in_scope:
                    groups[key].append(o)
                elif not o.is_sized and scope == "sized":
                    not_sized[key] += 1
                    groups.setdefault(key, [])
        for key in sorted(groups, key=lambda k: (labels.index(k[0]) if k[0] in labels else 99, k[1] != ALL, k[1], k[2] != ALL, k[2])):
            rows.append({"scope": scope, "method": key[0], "pattern": key[1], "criticality": key[2], **_aggregate(groups[key], not_sized.get(key, 0))})
    return rows


def _answered_by_own_method(outcome: Outcome) -> bool:
    """Whether the method's own numbers were used (not a fallback to the statistic). Always true for ``similarity`` and ``oar_statistic``; for
    ``auto`` it means SES, SBA or LightGBM answered."""
    answered = outcome.sized.answered_by
    if outcome.method in ("similarity", "oar_statistic"):
        return True
    if outcome.method == "auto":
        return answered in OWN_MODELS
    return answered == outcome.method


def _aggregate(group: Sequence[Outcome], not_sized: int) -> dict[str, Any]:
    sims = [(o, o.simulation) for o in group]
    demand = sum(s.demand_total for _, s in sims)
    served = sum(s.served_total for _, s in sims)
    cycles = sum(s.cycles_measured for _, s in sims)
    covered = sum(s.cycles_covered for _, s in sims)
    weighted_target = [(o.target, s.cycles_measured) for o, s in sims if o.target is not None and s.cycles_measured]
    target = (
        sum(t * w for t, w in weighted_target) / sum(w for _, w in weighted_target)
        if weighted_target
        else None
    )
    coverage = covered / cycles if cycles else None
    priced = [o for o in group if o.working_capital_zar is not None]
    return {
        "cases_sized": len(group),
        "answered_by_method": sum(1 for o in group if _answered_by_own_method(o)),
        "cases_not_sized": not_sized,
        "cases_with_stockout": sum(1 for _, s in sims if s.stockout_events > 0),
        "stockout_events": sum(s.stockout_events for _, s in sims),
        "fill_rate": served / demand if demand > 0 else None,
        "average_stock_units": sum(s.average_stock for _, s in sims),
        "working_capital_zar": sum(o.working_capital_zar for o in priced) if priced else None,
        "priced_cases": len(priced),
        "cycles_measured": cycles,
        "cycle_coverage": coverage,
        "target_service_level": target,
        "coverage_vs_target": (coverage - target) if coverage is not None and target is not None else None,
    }


# --- The database read ----------------------------------------------------------------------------------------------------


def load_cases(session, *, max_cases: int | None = None) -> tuple[list[Case], dict[str, int]]:
    """Every OAR material-plant of the feature store with a full 24-month effective window, as :class:`Case` objects.

    Reads only; ``max_cases`` keeps every k-th case (after sorting) so a trial run is quick and repeatable.
    """
    from sqlalchemy import select

    from app.initiatives.i7.recommendations import repository
    from app.models.i7_staging import StagedIssueLine, StagedMaterialPlant

    skipped: dict[str, int] = {}
    oar_run_id = repository.latest_oar_run(session)
    rows = sorted(repository.load_own_usage_inputs(session, oar_run_id), key=lambda r: (r.sap_material_number, r.sap_plant_code))
    eligible = []
    for row in rows:
        if (row.oar_window_months or 0) < TOTAL_MONTHS or row.oar_window_start is None:
            skipped["UNDER_24_MONTHS"] = skipped.get("UNDER_24_MONTHS", 0) + 1
        else:
            eligible.append(row)
    if max_cases and len(eligible) > max_cases:
        step = len(eligible) / max_cases
        eligible = [eligible[int(i * step)] for i in range(max_cases)]
    series = repository.load_effective_series(session, eligible)

    currency = {
        (m, p): c
        for m, p, c in session.execute(
            select(StagedMaterialPlant.sap_material_number, StagedMaterialPlant.sap_plant_code, StagedMaterialPlant.currency)
        )
    }
    wanted = {(r.sap_material_number, r.sap_plant_code) for r in eligible}
    lines: dict[tuple[str, str], list[tuple[date, float]]] = defaultdict(list)
    for m, p, posted, qty in session.execute(
        select(StagedIssueLine.sap_material_number, StagedIssueLine.sap_plant_code, StagedIssueLine.posting_date, StagedIssueLine.net_quantity)
    ):
        if (m, p) in wanted:
            lines[(m, p)].append((posted, float(qty)))

    cases = []
    for row in eligible:
        key = (row.sap_material_number, row.sap_plant_code)
        values = series.get(key)
        if values is None or len(values) != TOTAL_MONTHS:
            skipped["SERIES_NOT_24_MONTHS"] = skipped.get("SERIES_NOT_24_MONTHS", 0) + 1
            continue
        cases.append(
            Case(
                material=key[0], plant=key[1], criticality=row.criticality,
                first_month=oar_window.first_of_month(row.oar_window_start), series=tuple(values),
                issue_lines=tuple(sorted(lines.get(key, ()))),
                lead_time_days=row.oar_lead_time_days, lead_time_source=row.oar_lead_time_source,
                sigma_lead_time_days=row.oar_sigma_lead_time_days,
                unit_price=row.unit_price, currency=currency.get(key),
                similarity_rop=row.oar_rop, similarity_max=row.oar_max_stock,
            )
        )
    return cases, skipped
