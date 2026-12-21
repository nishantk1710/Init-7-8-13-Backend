"""Ageing of received-not-issued stock (user review, Dec 2026, observation 17)."""

from datetime import date

import pytest

from app.initiatives.i13 import grni_ageing as ageing


@pytest.mark.parametrize(
    ("days", "band"),
    [
        (30, ageing.UP_TO_3M),
        (90, ageing.UP_TO_3M),
        (91, ageing.M3_TO_6),
        (182, ageing.M3_TO_6),
        (183, ageing.M6_TO_12),
        (365, ageing.M6_TO_12),
        (366, ageing.OVER_12M),
        (4812, ageing.OVER_12M),  # a 2013 receipt from the review's screenshot
    ],
)
def test_band_of(days: int, band: str) -> None:
    assert ageing.band_of(days) == band


def test_no_plan_is_due_three_months_after_receipt() -> None:
    assert ageing.due_date(date(2026, 8, 17), None) == date(2026, 11, 17)
    # Calendar months: the end of November plus three is the end of February.
    assert ageing.due_date(date(2026, 11, 30), None) == date(2027, 2, 28)


def test_a_plan_sets_the_due_date() -> None:
    assert ageing.due_date(date(2026, 10, 1), date(2026, 10, 31)) == date(2026, 10, 31)


def test_outstanding_from_the_day_after_due() -> None:
    due = date(2026, 11, 17)
    assert not ageing.is_outstanding(due, date(2026, 11, 17))
    assert ageing.is_outstanding(due, date(2026, 11, 18))


def test_reference_date_is_the_day_the_age_was_measured_to() -> None:
    assert ageing.reference_date(date(2026, 8, 17), 123) == date(2026, 12, 18)


class TestRouteDaysRange:
    """``/api/i13/grni``'s age band, as days since GR, narrowed with ``min_days``."""

    def test_bands_map_to_day_ranges(self) -> None:
        from app.api.i13.usage import _days_range

        assert _days_range(None, None) == (None, None)
        assert _days_range(None, "UP_TO_3M") == (None, 90)
        assert _days_range(None, "3_TO_6M") == (91, 182)
        assert _days_range(None, "OVER_12M") == (366, None)

    def test_min_days_and_band_both_hold(self) -> None:
        from app.api.i13.usage import _days_range

        assert _days_range(30, "UP_TO_3M") == (30, 90)
        assert _days_range(120, "3_TO_6M") == (120, 182)
        assert _days_range(30, None) == (30, None)

    def test_an_unknown_band_is_a_422(self) -> None:
        from fastapi import HTTPException

        from app.api.i13.usage import _days_range

        with pytest.raises(HTTPException) as raised:
            _days_range(None, "3M")
        assert raised.value.status_code == 422
