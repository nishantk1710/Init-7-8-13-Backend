"""Pure quarter/period resolution -- no database needed."""

from datetime import date

import pytest

from app.initiatives.i7.reporting.period import resolve_quarter


def test_q1_resolves_to_dec_1_of_the_year_before_through_end_feb():
    assert resolve_quarter("Q1 2026") == (date(2025, 12, 1), date(2026, 2, 28))


def test_q2_resolves_to_mar_1_through_may_31():
    assert resolve_quarter("Q2 2026") == (date(2026, 3, 1), date(2026, 5, 31))


def test_q3_resolves_to_jun_1_through_aug_31():
    assert resolve_quarter("Q3 2026") == (date(2026, 6, 1), date(2026, 8, 31))


def test_q4_resolves_to_sep_1_through_nov_30():
    assert resolve_quarter("Q4 2026") == (date(2026, 9, 1), date(2026, 11, 30))


@pytest.mark.parametrize(
    "bad",
    [
        "q3 2026",  # lowercase
        "Q32026",  # no space
        "Q5 2026",  # out of range
        "Q0 2026",  # out of range
        "Quarter 3 2026",
        "2026 Q3",
        "",
        "Q3 26",  # 2-digit year
    ],
)
def test_malformed_quarter_strings_raise_value_error(bad):
    with pytest.raises(ValueError):
        resolve_quarter(bad)


def test_error_message_names_the_expected_format():
    with pytest.raises(ValueError, match=r"Q<1-4> <year>"):
        resolve_quarter("garbage")
