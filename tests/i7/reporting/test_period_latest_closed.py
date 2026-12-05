"""Latest-closed-quarter resolution -- pure function, no DB needed."""

from datetime import date

import pytest

from app.initiatives.i7.reporting.period import latest_closed_quarter


@pytest.mark.parametrize(
    "today,expected",
    [
        (date(2026, 10, 1), "Q3 2026"),  # Q4 2026 (Sep-Nov) in progress -> last closed is Q3 2026
        (date(2026, 12, 1), "Q4 2026"),  # Q1 2027 (Dec-Feb) starts -> wraps back to Q4 of the year before
        (date(2027, 1, 1), "Q4 2026"),  # still Q1 2027
        (date(2027, 3, 1), "Q1 2027"),  # Q2 2027 in progress -> Q1 2027
        (date(2027, 6, 1), "Q2 2027"),  # Q3 2027 in progress -> Q2 2027
    ],
)
def test_latest_closed_quarter_matches_expected_mapping(today, expected):
    assert latest_closed_quarter(today) == expected


def test_on_27_october_2026_the_latest_closed_quarter_is_q3_not_the_running_q4():
    # Today, at the time the automatic-generation work was scoped: Q4 2026 is only a month old.
    assert latest_closed_quarter(date(2026, 10, 27)) == "Q3 2026"


def test_the_last_day_of_q4_still_resolves_q3_and_the_1_december_run_date_resolves_q4():
    # The boundary is the day after quarter-end (the next run date), not the quarter-end day itself: on 30 Nov Q4 has
    # not closed yet.
    assert latest_closed_quarter(date(2026, 11, 30)) == "Q3 2026"
    assert latest_closed_quarter(date(2026, 12, 1)) == "Q4 2026"


@pytest.mark.parametrize(
    "today,quarter",
    [(date(2026, 10, 27), "Q3 2026"), (date(2026, 12, 1), "Q4 2026"), (date(2027, 3, 1), "Q1 2027")],
)
def test_the_resolved_quarter_is_always_complete_as_of_the_same_day(today, quarter):
    """The resolution and the completeness rule agree: whatever is "latest closed" is a finished period, so a report
    generated for it is never an in-progress one."""
    from app.initiatives.i7.reporting.period import is_period_complete, resolve_quarter

    assert latest_closed_quarter(today) == quarter
    assert is_period_complete(resolve_quarter(quarter)[1], today)


def test_latest_closed_quarter_any_day_within_a_quarter_gives_the_same_answer():
    # The 1st and the 15th of the same quarter must resolve identically --
    # the function only cares which quarter `today` falls in, not the exact day.
    assert latest_closed_quarter(date(2026, 9, 1)) == "Q3 2026"
    assert latest_closed_quarter(date(2026, 11, 30)) == "Q3 2026"
    # Q1 crosses the year: 1 Dec and 28 Feb are the same quarter.
    assert latest_closed_quarter(date(2026, 12, 1)) == latest_closed_quarter(date(2027, 2, 28)) == "Q4 2026"


def test_latest_closed_quarter_defaults_to_date_today():
    # No assertion on the actual value (that would just restate date.today()) --
    # only that the default path runs without requiring an explicit argument.
    result = latest_closed_quarter()
    assert isinstance(result, str) and result.startswith("Q")
