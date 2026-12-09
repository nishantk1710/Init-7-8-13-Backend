"""Period resolution for the I07 Deep-Dive Report: a quarter (``"Q3 2026"``) on the pipeline cycle.

Pure functions, deliberately kept separate from the aggregation service so
they are trivially unit-testable without a database session.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

_QUARTER_RE = re.compile(r"^Q([1-4])\s+(\d{4})$")

# A report quarter follows the I07 PIPELINE CYCLE, not the calendar: each quarter runs from one quarterly run date to
# the day before the next, so a quarter's report covers exactly the recommendations of one quarterly run. The run dates
# are the SAME settings the nightly scheduler uses (app/initiatives/i7/pipeline_scheduler.py) -- the
# ``I7_PIPELINE_QUARTERLY_DAY`` of every month in ``I7_PIPELINE_QUARTERLY_MONTHS`` -- so changing them moves the
# report quarters with the runs; nothing here hard-codes a month.
#
# Q1 is the quarter that contains 1 January, named by that January's year; Q2-Q4 follow in order. With the defaults
# (1 Mar / 1 Jun / 1 Sep / 1 Dec):
#
#   Q1 <Y> = 1 Dec <Y-1> - end Feb <Y>
#   Q2 <Y> = 1 Mar <Y>   - 31 May <Y>
#   Q3 <Y> = 1 Jun <Y>   - 31 Aug <Y>
#   Q4 <Y> = 1 Sep <Y>   - 30 Nov <Y>
#
# So the run of 1 December 2026 is Q1 2027 (1 Dec 2026 - 28 Feb 2027).

#: Quarters per year: the labels are ``Q1``-``Q4``, so the cycle needs exactly four run months.
QUARTERS_PER_YEAR = 4

#: Highest ``I7_PIPELINE_QUARTERLY_DAY``: a day that exists in every month (the scheduler's limit too).
MAX_RUN_DAY = 28


@dataclass(frozen=True)
class QuarterCycle:
    """The quarterly run dates: ``day`` of each month in ``months`` (sorted, four of them)."""

    months: tuple[int, ...]
    day: int

    def starts(self, *years: int) -> list[date]:
        """Every run date in ``years``, ascending."""
        return sorted(date(year, month, self.day) for year in years for month in self.months)


def parse_run_months(raw: object) -> tuple[int, ...]:
    """``" 12, 3 ,6,9 "`` -> ``(3, 6, 9, 12)``. Raises ``ValueError`` for a value that is not comma-separated
    months 1-12."""
    try:
        months = tuple(sorted({int(part) for part in str(raw).split(",") if part.strip()}))
    except ValueError:
        months = ()
    if not months or not all(1 <= m <= 12 for m in months):
        raise ValueError(f"I7_PIPELINE_QUARTERLY_MONTHS must be comma-separated months 1-12, got {raw!r}")
    return months


def cycle_from_settings(settings: object | None = None) -> QuarterCycle:
    """The quarter cycle the settings describe (the process settings by default).

    Raises ``ValueError`` when the settings cannot describe four quarters: not exactly four months, or a day outside
    1-28. The scheduler refuses the same settings, so the runs and the report quarters can never disagree.
    """
    if settings is None:
        from app.core.config import get_settings

        settings = get_settings()
    raw = getattr(settings, "i7_pipeline_quarterly_months", "3,6,9,12")
    months = parse_run_months(raw)
    if len(months) != QUARTERS_PER_YEAR:
        raise ValueError(
            f"I7_PIPELINE_QUARTERLY_MONTHS must name exactly {QUARTERS_PER_YEAR} months (one per report quarter), "
            f"got {raw!r}"
        )
    day = getattr(settings, "i7_pipeline_quarterly_day", 1)
    if not 1 <= day <= MAX_RUN_DAY:
        raise ValueError(f"I7_PIPELINE_QUARTERLY_DAY must be 1-{MAX_RUN_DAY}, got {day}")
    return QuarterCycle(months, day)


def _start_on_or_before(day: date, cycle: QuarterCycle) -> date:
    """The run date that starts the quarter ``day`` falls in."""
    return max(start for start in cycle.starts(day.year - 1, day.year) if start <= day)


def _next_start(start: date, cycle: QuarterCycle) -> date:
    """The run date after ``start``: the first day of the following quarter."""
    return min(s for s in cycle.starts(start.year, start.year + 1) if s > start)


def _quarter_starts(year: int, cycle: QuarterCycle) -> list[date]:
    """The start dates of Q1-Q4 of ``year``; Q1 is the quarter containing 1 January of ``year``."""
    starts = [_start_on_or_before(date(year, 1, 1), cycle)]
    while len(starts) < QUARTERS_PER_YEAR:
        starts.append(_next_start(starts[-1], cycle))
    return starts


def quarter_of(day: date, cycle: QuarterCycle | None = None) -> tuple[int, int]:
    """``(quarter, year)`` of the report quarter ``day`` falls in. With the default cycle: ``2026-12-05`` ->
    ``(1, 2027)``, ``2027-03-01`` -> ``(2, 2027)``."""
    cycle = cycle or cycle_from_settings()
    start = _start_on_or_before(day, cycle)
    for year in (start.year, start.year + 1):
        starts = _quarter_starts(year, cycle)
        if start in starts:
            return starts.index(start) + 1, year
    raise AssertionError(f"no report quarter starts on {start}")  # unreachable: every run date starts a quarter


def quarter_label(day: date, cycle: QuarterCycle | None = None) -> str:
    """The label of the report quarter ``day`` falls in: ``2026-12-05`` -> ``"Q1 2027"`` (default cycle)."""
    q, year = quarter_of(day, cycle)
    return f"Q{q} {year}"


def latest_closed_quarter(today: date | None = None, cycle: QuarterCycle | None = None) -> str:
    """The most recently *completed* report quarter as of ``today`` (defaults to :func:`date.today`), formatted the
    way :func:`resolve_quarter` accepts it.

    Lets a caller (API endpoint, CLI, the nightly step) ask for "whatever quarter just closed" without computing the
    quarter itself -- the one place this arithmetic lives. The current quarter is always in progress, so the latest
    *closed* one is the quarter of the day before the current one started (default cycle)::

        2026-12-05 (Q1 2027 in progress, since the run of 1 Dec) -> "Q4 2026" (1 Sep - 30 Nov 2026)
        2027-03-01 (Q2 2027 in progress)                         -> "Q1 2027" (1 Dec 2026 - 28 Feb 2027)
    """
    today = today or date.today()
    cycle = cycle or cycle_from_settings()
    return quarter_label(_start_on_or_before(today, cycle) - timedelta(days=1), cycle)


def resolve_quarter(quarter: str, cycle: QuarterCycle | None = None) -> tuple[date, date]:
    """Parse a quarter label into ``(period_start, period_end)``, both inclusive, on the run cycle above. With the
    default cycle: ``"Q1 2027"`` -> ``(2026-12-01, 2027-02-28)``, ``"Q2 2027"`` -> ``(2027-03-01, 2027-05-31)``.

    ``period_end`` is the last day of the quarter (inclusive), not the first day of the next -- callers that need a
    half-open range for a ``< period_end_exclusive`` filter should add one day themselves rather than this function
    silently picking a convention for them.

    Raises ``ValueError`` for anything that does not match ``"Q<1-4> <year>"`` exactly (e.g. lowercase ``"q3 2026"``,
    missing space, non-1..4 quarter).
    """
    match = _QUARTER_RE.match(quarter.strip())
    if not match:
        raise ValueError(
            f"'{quarter}' is not a valid quarter string; expected format 'Q<1-4> <year>', "
            "e.g. 'Q3 2026'."
        )
    q = int(match.group(1))
    year = int(match.group(2))
    cycle = cycle or cycle_from_settings()
    start = _quarter_starts(year, cycle)[q - 1]
    return start, _next_start(start, cycle) - timedelta(days=1)


def recent_quarters(today: date | None = None, count: int = 6, cycle: QuarterCycle | None = None) -> list[str]:
    """The quarter ``today`` falls in and the ``count - 1`` before it, newest first. With the default cycle, on
    2026-12-05: ``["Q1 2027", "Q4 2026", "Q3 2026", ...]``. What a picker offers -- the frontend asks the API for this
    instead of computing quarters itself."""
    today = today or date.today()
    cycle = cycle or cycle_from_settings()
    labels: list[str] = []
    day = today
    for _ in range(count):
        labels.append(quarter_label(day, cycle))
        day = _start_on_or_before(day, cycle) - timedelta(days=1)
    return labels


# --- The months of a period, and how much of it has happened -----------------------------------------

_MONTH_ABBREVIATIONS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def month_label(month: date) -> str:
    """``date(2026, 10, 1)`` -> ``"Oct 2026"``."""
    return f"{_MONTH_ABBREVIATIONS[month.month - 1]} {month.year}"


def exclusive_end_of(period_end: date) -> date:
    """The day after ``period_end``: the exclusive upper bound every period filter uses, so a quarter ending
    on 31 December is ``< 1 January`` and a row stamped late on the 31st is still inside it."""
    return period_end + timedelta(days=1)


def months_of(period_start: date, period_end: date) -> list[date]:
    """The first day of every calendar month from ``period_start`` to ``period_end`` inclusive -- the three
    months of a quarter. Year transitions roll over (Q4 2026 is Oct, Nov, Dec; Q1 2027 follows)."""
    months: list[date] = []
    current = date(period_start.year, period_start.month, 1)
    while current <= period_end:
        months.append(current)
        current = date(current.year + 1, 1, 1) if current.month == 12 else date(current.year, current.month + 1, 1)
    return months


def reporting_cutoff(period_end: date, today: date | None = None) -> date:
    """The last day a report can speak for: the period's end, or today while the period is still running."""
    today = today or date.today()
    return min(period_end, today)


def is_period_complete(period_end: date, today: date | None = None) -> bool:
    """A period is complete once its last day has passed."""
    today = today or date.today()
    return today > period_end


def month_state(month: date, period_end: date, today: date | None = None) -> str:
    """``ended`` / ``in_progress`` / ``not_started`` for one month of a period, as of ``today``."""
    today = today or date.today()
    next_month = date(month.year + 1, 1, 1) if month.month == 12 else date(month.year, month.month + 1, 1)
    if today >= next_month:
        return "ended"
    if today >= month:
        return "in_progress"
    return "not_started"
