"""Period resolution for the I07 Deep-Dive Report: a quarter (``"Q3 2026"``) on the pipeline cycle, or a calendar month
(``"Oct 2026"``).

Pure functions, deliberately kept separate from the aggregation service so
they are trivially unit-testable without a database session.

A monthly report is the same report over one month. It is saved in the same table under its own label, which never
collides with a quarter's (``"Oct 2026"`` against ``"Q4 2026"``), so the table needed no change; the code and routes
keep the name "quarterly" for that reason, and :func:`period_kind` says which kind a label is.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

_QUARTER_RE = re.compile(r"^Q([1-4])\s+(\d{4})$")

# A report quarter follows the I07 PIPELINE CYCLE, not the calendar: the quarterly pipeline runs on 1 Dec, 1 Mar, 1 Jun
# and 1 Sep (``I7_PIPELINE_QUARTERLY_MONTHS``, default 3,6,9,12 -- tests/i7/reporting/test_period_cycle.py keeps the two
# in step), and each quarter runs from one run date to the day before the next, so a quarter's report covers exactly
# the recommendations of one quarterly run. The cycle starts in December:
#
#   Q1 <Y> = 1 Dec <Y-1> - end Feb <Y>    (named by the year it ends in)
#   Q2 <Y> = 1 Mar <Y>   - 31 May <Y>
#   Q3 <Y> = 1 Jun <Y>   - 31 Aug <Y>
#   Q4 <Y> = 1 Sep <Y>   - 30 Nov <Y>
#
# So the run of 1 December 2026 is Q1 2027 (1 Dec 2026 - 28 Feb 2027).

#: The month each quarter starts in: Q1 starts in December of the previous year.
QUARTER_START_MONTH = {1: 12, 2: 3, 3: 6, 4: 9}


def quarter_of(day: date) -> tuple[int, int]:
    """``(quarter, year)`` of the report quarter ``day`` falls in: ``2026-12-05`` -> ``(1, 2027)``, ``2027-03-01`` ->
    ``(2, 2027)``."""
    if day.month == 12:
        return 1, day.year + 1
    return day.month // 3 + 1, day.year  # Jan-Feb 1, Mar-May 2, Jun-Aug 3, Sep-Nov 4


def quarter_label(day: date) -> str:
    """The label of the report quarter ``day`` falls in: ``2026-12-05`` -> ``"Q1 2027"``."""
    q, year = quarter_of(day)
    return f"Q{q} {year}"


def latest_closed_quarter(today: date | None = None) -> str:
    """The most recently *completed* report quarter as of ``today`` (defaults to :func:`date.today`), formatted the
    way :func:`resolve_quarter` accepts it.

    Lets a caller (API endpoint, CLI, external scheduler) ask for "whatever quarter just closed" without computing the
    quarter itself -- the one place this arithmetic lives. The current quarter is always in progress, so the latest
    *closed* one is always the previous one::

        2026-12-05 (Q1 2027 in progress, since the run of 1 Dec) -> "Q4 2026" (1 Sep - 30 Nov 2026)
        2027-03-01 (Q2 2027 in progress)                         -> "Q1 2027" (1 Dec 2026 - 28 Feb 2027)
    """
    today = today or date.today()
    q, year = quarter_of(today)
    if q == 1:
        return f"Q4 {year - 1}"
    return f"Q{q - 1} {year}"


def resolve_quarter(quarter: str) -> tuple[date, date]:
    """Parse a quarter label into ``(period_start, period_end)``, both inclusive, on the pipeline cycle above:
    ``"Q1 2027"`` -> ``(2026-12-01, 2027-02-28)``, ``"Q2 2027"`` -> ``(2027-03-01, 2027-05-31)``.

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

    start_month = QUARTER_START_MONTH[q]
    start = date(year - 1 if q == 1 else year, start_month, 1)
    end_month = (start_month + 1) % 12 + 1  # two months after the start
    end_year = year
    period_end = date(end_year, end_month, calendar.monthrange(end_year, end_month)[1])
    return start, period_end


# --- The months of a period, and how much of it has happened -----------------------------------------

_MONTH_ABBREVIATIONS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def month_label(month: date) -> str:
    """``date(2026, 10, 1)`` -> ``"Oct 2026"``."""
    return f"{_MONTH_ABBREVIATIONS[month.month - 1]} {month.year}"


_MONTH_RE = re.compile(r"^(" + "|".join(_MONTH_ABBREVIATIONS) + r")\s+(\d{4})$")

#: The two kinds of period a report can cover.
QUARTER, MONTH = "quarter", "month"


def latest_closed_month(today: date | None = None) -> str:
    """The most recently *completed* calendar month as of ``today``, in the form :func:`resolve_period` accepts.
    The current month is always in progress, so this is always the previous one, wrapping the year at January::

        2026-11-01 -> "Oct 2026"
        2027-01-01 -> "Dec 2026"
    """
    today = today or date.today()
    return month_label(date(today.year, today.month, 1) - timedelta(days=1))


def latest_closed_period(kind: str, today: date | None = None) -> str:
    """The latest closed period of ``kind`` (``"quarter"`` or ``"month"``)."""
    if kind == MONTH:
        return latest_closed_month(today)
    if kind == QUARTER:
        return latest_closed_quarter(today)
    raise ValueError(f"unknown period kind '{kind}'; expected '{QUARTER}' or '{MONTH}'")


def period_kind(label: str) -> str:
    """``"quarter"`` for ``"Q4 2026"``, ``"month"`` for ``"Oct 2026"``; ``ValueError`` for anything else."""
    text = label.strip()
    if _QUARTER_RE.match(text):
        return QUARTER
    if _MONTH_RE.match(text):
        return MONTH
    raise ValueError(
        f"'{label}' is not a valid report period; expected a quarter 'Q<1-4> <year>' (e.g. 'Q3 2026') "
        "or a month '<Mon> <year>' (e.g. 'Oct 2026')."
    )


def resolve_period(label: str) -> tuple[date, date]:
    """Parse a quarter or a month label into ``(period_start, period_end)``, both inclusive.

    ``"Q3 2026"`` -> ``(2026-06-01, 2026-08-31)`` and ``"Oct 2026"`` -> ``(2026-10-01, 2026-10-31)``. As with
    :func:`resolve_quarter` the end is the last day of the period, not the first of the next. Raises ``ValueError``
    for anything that is neither form exactly (lowercase, no space, an unknown month).
    """
    if period_kind(label) == QUARTER:
        return resolve_quarter(label)
    match = _MONTH_RE.match(label.strip())
    assert match is not None  # period_kind just matched it
    month = _MONTH_ABBREVIATIONS.index(match.group(1)) + 1
    year = int(match.group(2))
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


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
