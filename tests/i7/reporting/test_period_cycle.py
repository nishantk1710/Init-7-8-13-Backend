"""Report quarters follow the I07 pipeline cycle: each quarter starts on a quarterly run date and ends the day before
the next, so a quarter's report covers exactly one quarterly run. The run dates are the scheduler's own settings
(I7_PIPELINE_QUARTERLY_MONTHS / _DAY); with the defaults the cycle starts in December."""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.initiatives.i7.reporting.period import (
    QuarterCycle,
    cycle_from_settings,
    latest_closed_quarter,
    quarter_label,
    resolve_quarter,
)


@pytest.mark.parametrize(
    ("label", "start", "end"),
    [
        ("Q1 2027", date(2026, 12, 1), date(2027, 2, 28)),
        ("Q2 2027", date(2027, 3, 1), date(2027, 5, 31)),
        ("Q3 2027", date(2027, 6, 1), date(2027, 8, 31)),
        ("Q4 2027", date(2027, 9, 1), date(2027, 11, 30)),
        ("Q1 2028", date(2027, 12, 1), date(2028, 2, 29)),  # leap year
    ],
)
def test_each_quarter_runs_from_one_run_date_to_the_day_before_the_next(label, start, end) -> None:
    assert resolve_quarter(label) == (start, end)


def test_the_run_of_1_december_2026_starts_q1_2027() -> None:
    assert quarter_label(date(2026, 12, 1)) == "Q1 2027"
    assert quarter_label(date(2027, 2, 28)) == "Q1 2027"
    assert quarter_label(date(2027, 3, 1)) == "Q2 2027"


@pytest.mark.parametrize(
    ("today", "closed"),
    [
        (date(2026, 12, 5), "Q4 2026"),
        (date(2027, 2, 28), "Q4 2026"),
        (date(2027, 3, 1), "Q1 2027"),
        (date(2027, 6, 1), "Q2 2027"),
        (date(2027, 9, 1), "Q3 2027"),
        (date(2027, 12, 1), "Q4 2027"),
    ],
)
def test_the_latest_closed_quarter_closes_on_the_next_run_date(today, closed) -> None:
    assert latest_closed_quarter(today) == closed


def test_the_quarters_cover_every_day_once() -> None:
    day = date(2026, 1, 1)
    while day < date(2030, 1, 1):
        start, end = resolve_quarter(quarter_label(day))
        assert start <= day <= end
        assert resolve_quarter(quarter_label(end + timedelta(days=1)))[0] == end + timedelta(days=1)
        day += timedelta(days=1)


def test_the_default_cycle_is_the_scheduler_default() -> None:
    """The report quarters come from the same settings as the runs, so their defaults are the scheduler's."""
    defaults = Settings(_env_file=None)
    assert cycle_from_settings(defaults) == QuarterCycle((3, 6, 9, 12), 1)


def _settings(months: str, day: int = 1) -> SimpleNamespace:
    return SimpleNamespace(i7_pipeline_quarterly_months=months, i7_pipeline_quarterly_day=day)


def test_the_quarters_move_with_the_run_months_setting() -> None:
    """Runs on 1 Jan/Apr/Jul/Oct give calendar quarters; nothing in the report is hard-coded to December."""
    calendar = cycle_from_settings(_settings("1,4,7,10"))
    assert resolve_quarter("Q1 2027", calendar) == (date(2027, 1, 1), date(2027, 3, 31))
    assert resolve_quarter("Q4 2027", calendar) == (date(2027, 10, 1), date(2027, 12, 31))
    assert quarter_label(date(2026, 12, 5), calendar) == "Q4 2026"
    assert latest_closed_quarter(date(2027, 1, 1), calendar) == "Q4 2026"
    assert latest_closed_quarter(date(2026, 12, 31), calendar) == "Q3 2026"


def test_the_quarters_move_with_the_run_day_setting() -> None:
    mid_month = cycle_from_settings(_settings("3,6,9,12", day=15))
    assert resolve_quarter("Q1 2027", mid_month) == (date(2026, 12, 15), date(2027, 3, 14))
    assert latest_closed_quarter(date(2027, 3, 14), mid_month) == "Q4 2026"
    assert latest_closed_quarter(date(2027, 3, 15), mid_month) == "Q1 2027"


@pytest.mark.parametrize("months", ["1,4,7,10", "2,5,8,11", "3,6,9,12", "1,2,3,4"])
@pytest.mark.parametrize("day", [1, 28])
def test_every_cycle_covers_every_day_once_and_each_quarter_starts_on_a_run_date(months, day) -> None:
    cycle = cycle_from_settings(_settings(months, day))
    day_ = date(2025, 1, 1)
    while day_ < date(2028, 1, 1):
        start, end = resolve_quarter(quarter_label(day_, cycle), cycle)
        assert start <= day_ <= end
        assert (start.month, start.day) in {(m, day) for m in cycle.months}
        assert resolve_quarter(quarter_label(end + timedelta(days=1), cycle), cycle)[0] == end + timedelta(days=1)
        day_ += timedelta(days=1)


@pytest.mark.parametrize(
    ("months", "day"), [("6,12", 1), ("3,6,9,12,1", 1), ("", 1), ("3,13,6,9", 1), ("march", 1), ("3,6,9,12", 29)]
)
def test_settings_that_cannot_describe_four_quarters_are_refused(months, day) -> None:
    with pytest.raises(ValueError, match="I7_PIPELINE_QUARTERLY"):
        cycle_from_settings(_settings(months, day))
