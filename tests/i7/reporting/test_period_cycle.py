"""Report quarters follow the I07 pipeline cycle: each quarter starts on a quarterly run date and ends the day before
the next, so a quarter's report covers exactly one quarterly run. The cycle starts in December."""

from datetime import date, timedelta

import pytest

from app.core.config import Settings
from app.initiatives.i7.reporting.period import (
    QUARTER_START_MONTH,
    latest_closed_quarter,
    quarter_label,
    resolve_period,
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
    assert resolve_period(label) == (start, end)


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


def test_the_quarters_start_on_the_pipeline_run_months() -> None:
    """Changing I7_PIPELINE_QUARTERLY_MONTHS without the report quarters (or the reverse) would make a report cover
    parts of two runs. Keep them in step."""
    run_months = {int(m) for m in str(Settings.model_fields["i7_pipeline_quarterly_months"].default).split(",")}
    assert run_months == set(QUARTER_START_MONTH.values())
    assert Settings.model_fields["i7_pipeline_quarterly_day"].default == 1
