"""An OAR material's own-usage inputs, over the 24-month window.

Phase 1 of the switchable OAR sizing methods (``docs/i07_oar_sizing_methods.md``, section 5). PURE: no database, no
clock. The feature build reads the rows and hands them in; this module decides.

What it produces, for an OAR material-plant only, as columns of their own (``MaterialFeature.oar_*``):

* the **effective window** -- months since the material-plant existed, capped at the demand window, and where that
  start came from (``age_source``);
* the usage statistics over that window (monthly mean and standard deviation, non-zero mean and deviation, ADI,
  CV-squared) and the Syntetos-Boylan pattern -- computed even for a COLD_START row, whose ``demand_class`` is
  UNCLASSIFIED because the history gate did not pass;
* the **history tier** (RICH / SPARSE / NONE / TOO_NEW / MISSING_DATA);
* the **issue-size** statistics (mean, p75, max, and where they came from);
* the OAR **lead time**, with its source and spread.

``demand_class``, ``adi`` and ``history_status`` are not touched, so nothing that reads them for a stock item, or for
the similarity path, changes. No threshold is a literal here: each comes from the policy it belongs to.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from statistics import median
from typing import Any, Iterable, Sequence

from app.initiatives.i7.contracts import ConsumptionSeries, DemandPattern
from app.initiatives.i7.features.classification import HistoryStatus, classify_demand
from app.initiatives.i7.features.statistics import demand_statistics
from app.initiatives.i7.policy import ClassificationPolicy, HistoryGatePolicy, LeadTimePolicy


class AgeSource(StrEnum):
    """Where the start of the material-plant's own-usage window came from."""

    ERSDA = "ERSDA"
    """MARA.ERSDA, the material's creation date."""
    FIRST_MOVEMENT = "FIRST_MOVEMENT"
    """The first goods movement in the extract, used only when it is after the extract's first staged month."""
    ASSUMED = "ASSUMED"
    """The first movement is at the extract start, or neither source exists: the material is treated as at least
    window-old and the window is not shortened."""


class HistoryTier(StrEnum):
    RICH = "RICH"
    SPARSE = "SPARSE"
    NONE = "NONE"
    TOO_NEW = "TOO_NEW"
    MISSING_DATA = "MISSING_DATA"


class IssueSizeSource(StrEnum):
    ISSUE_LINES = "ISSUE_LINES"
    """Single issues from the staged issue lines: mean, p75 and max are available."""
    MONTHLY_AVERAGE = "MONTHLY_AVERAGE"
    """Monthly net quantity divided by the issue count. Only the mean exists."""


class LeadTimeSource(StrEnum):
    PLIFZ = "PLIFZ"
    PO_MEDIAN = "PO_MEDIAN"
    POLICY_DEFAULT = "POLICY_DEFAULT"
    NONE = "NONE"
    """No source answered; the row is not evaluable (``NOT_EVALUABLE_LEAD_TIME``)."""


def first_of_month(value: date) -> date:
    return date(value.year, value.month, 1)


def months_between(first: date, last: date) -> int:
    """Whole calendar months from ``first`` to ``last`` inclusive (both first-of-month); 0 when ``last`` precedes ``first``."""
    count = (last.year - first.year) * 12 + (last.month - first.month) + 1
    return max(count, 0)


# --- The effective window -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EffectiveWindow:
    start: date
    end: date
    months: int
    age_source: AgeSource


def suspect_ersda_dates(created_dates: Iterable[tuple[str, date | None]], threshold: int) -> frozenset[date]:
    """MARA creation dates shared by at least ``threshold`` DIFFERENT materials: a mass migration or load.

    ``created_dates`` is ``(material, ERSDA)`` pairs (a material at several plants may appear more than once; it counts
    once). Such a date says when a batch was loaded, not when each material came into existence, so it is not used as
    an age (:func:`effective_window`). The threshold is ``OarSizingPolicy.ersda_shared_date_threshold``.
    """
    materials_by_date: dict[date, set[str]] = {}
    for material, created in created_dates:
        if created is not None:
            materials_by_date.setdefault(created, set()).add(material)
    return frozenset(day for day, materials in materials_by_date.items() if len(materials) >= threshold)


def effective_window(
    demand_window: tuple[date, date],
    first_staged_month: date | None,
    created_on: date | None,
    first_movement: date | None,
    suspect_dates: frozenset[date] = frozenset(),
) -> EffectiveWindow:
    """The window the material-plant's own usage is read over, and where its start came from.

    Order: the material's creation date (ERSDA), then the first goods movement, then "at least window-old".

    * A creation date before the window starts leaves the window whole (and is still the source: the age is known).
    * A creation date in ``suspect_dates`` (shared by a batch of materials: a mass migration) is ignored, as if absent.
    * The first movement counts only when it is AFTER the extract's first staged month. At the extract start we
      cannot tell a new material from one whose earlier history was not delivered, so it is assumed window-old and
      the window is not shortened.
    * Months before the start are not zeros: they are not in the window.
    * A start after the window's end gives a window of 0 months.
    """
    window_start, window_end = demand_window
    if created_on is not None and created_on in suspect_dates:
        # A date shared by a batch of materials is a migration date: ignored, and the next source is tried.
        created_on = None
    if created_on is not None:
        start, source = max(window_start, first_of_month(created_on)), AgeSource.ERSDA
    elif (
        first_movement is not None
        and first_staged_month is not None
        and first_of_month(first_movement) > first_of_month(first_staged_month)
    ):
        start, source = max(window_start, first_of_month(first_movement)), AgeSource.FIRST_MOVEMENT
    else:
        start, source = window_start, AgeSource.ASSUMED
    return EffectiveWindow(start=start, end=window_end, months=months_between(start, window_end), age_source=source)


def monthly_series(rows: Sequence[tuple[date, Decimal, Any]] | None, window: EffectiveWindow) -> tuple[Decimal, ...]:
    """The effective window's monthly net quantities, oldest first, zeros included, each floored at 0.

    The series the statistics in :func:`oar_columns` are computed over, as plain numbers: what the SES and SBA sizers
    fit. ``rows`` are the staged ``(month, net quantity, unit)`` rows of one material-plant; a month with no row is a zero.
    A window of 0 months is an empty series.
    """
    by_month = {first_of_month(period): quantity for period, quantity, *_ in (rows or ())}
    out: list[Decimal] = []
    period = window.start
    for _ in range(window.months):
        out.append(max(by_month.get(period, Decimal(0)), Decimal(0)))
        period = date(period.year + (period.month == 12), period.month % 12 + 1, 1)
    return tuple(out)


# --- History tier -------------------------------------------------------------------------------------------------


def history_tier(
    history_status: str | None, effective_months: int, net_issues: int, gate: HistoryGatePolicy
) -> HistoryTier:
    """The tier, from the stored ``history_status`` and the effective window.

    ::

        MISSING_DATA                       -> MISSING_DATA  (fail closed)
        NO_HISTORY                         -> NONE
        SUFFICIENT, window >= minimum      -> RICH
        COLD_START (or a too-short window) -> NONE   when it has no net issue in the window
                                              TOO_NEW when the window is under the gate's minimum months
                                              SPARSE  otherwise

    An unknown or missing status fails closed to MISSING_DATA: a tier is never guessed.
    """
    try:
        status = HistoryStatus((history_status or "").strip().upper())
    except ValueError:
        return HistoryTier.MISSING_DATA
    if status is HistoryStatus.MISSING_DATA:
        return HistoryTier.MISSING_DATA
    if status is HistoryStatus.NO_HISTORY:
        return HistoryTier.NONE
    too_short = effective_months < gate.minimum_history_months
    if status is HistoryStatus.SUFFICIENT and not too_short:
        return HistoryTier.RICH
    if net_issues <= 0:
        return HistoryTier.NONE
    return HistoryTier.TOO_NEW if too_short else HistoryTier.SPARSE


# --- Issue sizes --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class IssueSizes:
    mean: Decimal | None
    p75: Decimal | None
    maximum: Decimal | None
    source: IssueSizeSource | None


def _percentile(values: Sequence[float], percent: float) -> float:
    """Linear interpolation between order statistics (the usual definition; ``numpy.percentile`` default)."""
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * percent / 100.0
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _decimal(value: float) -> Decimal:
    return Decimal(str(round(value, 6)))


def issue_sizes(sizes: Sequence[float] | None, total_qty: Decimal, net_issue_events: int) -> IssueSizes:
    """Mean, p75 and max issue size; the staged single issues when there are any, else the monthly average.

    With no single issues the mean is the window's net quantity over its net issue count and ``p75`` and ``max`` are
    not available (``None``, never the mean): a method that needs them must say it used the mean.
    """
    usable = [size for size in (sizes or ()) if size > 0]
    if usable:
        return IssueSizes(
            mean=_decimal(sum(usable) / len(usable)),
            p75=_decimal(_percentile(usable, 75)),
            maximum=_decimal(max(usable)),
            source=IssueSizeSource.ISSUE_LINES,
        )
    if net_issue_events > 0 and total_qty > 0:
        return IssueSizes(
            mean=(total_qty / Decimal(net_issue_events)).quantize(Decimal("0.000001")),
            p75=None,
            maximum=None,
            source=IssueSizeSource.MONTHLY_AVERAGE,
        )
    return IssueSizes(None, None, None, None)


# --- Lead time ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OarLeadTime:
    days: Decimal | None
    source: LeadTimeSource
    sigma_days: Decimal | None


def median_po_lead_time(days: Sequence[int | float] | None, policy: LeadTimePolicy) -> Decimal | None:
    """The median observed PO lead time (goods receipt minus PO creation), over the valid ones only.

    "Valid" is the lead-time policy's own range (``minimum_valid_days`` to ``maximum_valid_days``); cancelled orders
    are not passed in. ``None`` when none is valid.
    """
    valid = [
        float(value)
        for value in (days or ())
        if value is not None and policy.minimum_valid_days <= value <= policy.maximum_valid_days
    ]
    return _decimal(median(valid)) if valid else None


def oar_lead_time(
    planned_delivery_days: int | None,
    po_median_days: Decimal | None,
    default_days: int | None,
    policy: LeadTimePolicy,
) -> OarLeadTime:
    """Lead time for an OAR material-plant, and where it came from.

    MARC PLIFZ first, exactly as ``inventory.lead_time.analyse`` uses it. Only when PLIFZ is missing or 0: the median
    observed PO lead time, then the policy default, else no lead time (``source = NONE``; the row is not evaluable).
    The spread is the existing rule whatever the source: ``planned_delivery_variability_factor`` (0.3) times the
    lead time. Stock items never use this function.
    """
    factor = Decimal(str(policy.planned_delivery_variability_factor))
    if planned_delivery_days is not None and planned_delivery_days > 0:
        days, source = Decimal(planned_delivery_days), LeadTimeSource.PLIFZ
    elif po_median_days is not None and po_median_days > 0:
        days, source = po_median_days, LeadTimeSource.PO_MEDIAN
    elif default_days is not None and default_days > 0:
        days, source = Decimal(default_days), LeadTimeSource.POLICY_DEFAULT
    else:
        return OarLeadTime(None, LeadTimeSource.NONE, None)
    return OarLeadTime(days, source, days * factor)


# --- Everything, as the feature row's columns ---------------------------------------------------------------------


OAR_COLUMNS: tuple[str, ...] = (
    "oar_history_tier",
    "oar_age_source",
    "oar_window_start",
    "oar_window_months",
    "oar_demand_months",
    "oar_issue_events",
    "oar_total_qty",
    "oar_mean_monthly_qty",
    "oar_std_monthly_qty",
    "oar_mean_nonzero_qty",
    "oar_std_nonzero_qty",
    "oar_adi",
    "oar_cv_squared",
    "oar_demand_pattern",
    "oar_mean_issue_size",
    "oar_p75_issue_size",
    "oar_max_issue_size",
    "oar_issue_size_source",
    "oar_lead_time_days",
    "oar_lead_time_source",
    "oar_sigma_lead_time_days",
)


def empty_columns() -> dict[str, Any]:
    """Every ``oar_*`` column as NULL: what a material-plant outside OAR scope carries."""
    return {name: None for name in OAR_COLUMNS}


def oar_columns(
    *,
    window: EffectiveWindow | None,
    series: ConsumptionSeries | None,
    net_issue_events: int,
    single_issue_sizes: Sequence[float] | None,
    history_status: str | None,
    lead_time: OarLeadTime,
    gate: HistoryGatePolicy,
    classification: ClassificationPolicy,
) -> dict[str, Any]:
    """The ``oar_*`` columns of one OAR material-plant.

    ``window`` and ``series`` are ``None`` when the demand window cannot be used (a month of it is missing or
    incomplete): the statistics are then left NULL -- never zeros, never a guess -- and the tier follows the stored
    ``history_status`` (MISSING_DATA when the material has consumption at all).
    """
    columns = empty_columns()
    columns["oar_lead_time_days"] = lead_time.days
    columns["oar_lead_time_source"] = lead_time.source.value
    columns["oar_sigma_lead_time_days"] = lead_time.sigma_days

    if window is None or series is None:
        # The window cannot be vouched for, so no tier can be: MISSING_DATA -- unless the material has no consumption
        # at all, which is NONE whatever the window.
        no_consumption = (history_status or "").strip().upper() == HistoryStatus.NO_HISTORY.value
        columns["oar_history_tier"] = (HistoryTier.NONE if no_consumption else HistoryTier.MISSING_DATA).value
        return columns

    statistics = demand_statistics(series)
    sizes = issue_sizes(single_issue_sizes, statistics.total_demand, net_issue_events)
    pattern = classify_demand(statistics.adi.value, statistics.cv_squared.value, classification)

    columns.update(
        {
            "oar_history_tier": history_tier(history_status, window.months, net_issue_events, gate).value,
            "oar_age_source": window.age_source.value,
            "oar_window_start": window.start,
            "oar_window_months": window.months,
            "oar_demand_months": statistics.non_zero_periods,
            "oar_issue_events": net_issue_events,
            "oar_total_qty": statistics.total_demand if statistics.total_periods else None,
            "oar_mean_monthly_qty": statistics.mean_all_periods,
            "oar_std_monthly_qty": statistics.std_dev_all_periods,
            "oar_mean_nonzero_qty": statistics.mean_non_zero,
            "oar_std_nonzero_qty": statistics.std_dev_non_zero,
            "oar_adi": statistics.adi.value,
            "oar_cv_squared": statistics.cv_squared.value,
            "oar_demand_pattern": pattern.value if isinstance(pattern, DemandPattern) else str(pattern),
            "oar_mean_issue_size": sizes.mean,
            "oar_p75_issue_size": sizes.p75,
            "oar_max_issue_size": sizes.maximum,
            "oar_issue_size_source": sizes.source.value if sizes.source else None,
        }
    )
    return columns

