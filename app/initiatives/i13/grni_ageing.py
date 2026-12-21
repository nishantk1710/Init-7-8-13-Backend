"""Ageing of stock received but not issued (user review, Dec 2026, observation 17).

VZI wants the received-not-issued lines split by how long the stock has sat
in the store, so each plant can be sent its own list:

* **Age band** -- months since the line's last goods receipt: up to 3, 3-6,
  6-12, and over 12 (some receipts go back to 2013; they get their own band
  so they can be cleaned up rather than hidden). Measured in days so the
  bands are exact: 1-90, 91-182, 183-365, 366+.
* **Due / outstanding** -- a line is due for issue by its consumption plan's
  next planned issue date when it has one; with no plan, VZI's default is
  3 months after receipt. After that date the line is outstanding.

Pure: no database and no clock. ``as_of`` is the snapshot's reference date,
the same day ``days_since_gr`` was measured to.
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta

UP_TO_3M, M3_TO_6, M6_TO_12, OVER_12M = "UP_TO_3M", "3_TO_6M", "6_TO_12M", "OVER_12M"

#: (lowest, highest) days since the last goods receipt; ``None`` is open-ended.
AGE_BANDS: dict[str, tuple[int | None, int | None]] = {
    UP_TO_3M: (None, 90),
    M3_TO_6: (91, 182),
    M6_TO_12: (183, 365),
    OVER_12M: (366, None),
}

AGE_BAND_LABELS = {
    UP_TO_3M: "Up to 3 months",
    M3_TO_6: "3-6 months",
    M6_TO_12: "6-12 months",
    OVER_12M: "Over 12 months",
}

#: With no consumption plan, a received line is due for issue this many months after receipt.
DEFAULT_DUE_MONTHS = 3


def band_of(days_since_gr: int) -> str:
    """The age band a line falls in."""
    for band, (low, high) in AGE_BANDS.items():
        if (low is None or days_since_gr >= low) and (high is None or days_since_gr <= high):
            return band
    return OVER_12M  # unreachable: the bands cover every day count


def add_months(day: date, months: int) -> date:
    """Calendar months; 30 Nov + 3 months is 28 Feb (or 29th), not 2 Mar."""
    index = day.month - 1 + months
    year, month = day.year + index // 12, index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def due_date(
    last_gr_date: date, next_planned_issue_date: date | None, *, default_months: int = DEFAULT_DUE_MONTHS
) -> date:
    """When the received stock should have been issued: the plan's next
    planned issue date, else ``default_months`` after the last receipt."""
    return next_planned_issue_date or add_months(last_gr_date, default_months)


def is_outstanding(due: date, as_of: date) -> bool:
    """Past its due date on ``as_of``: the day after the due date onwards."""
    return as_of > due


def reference_date(last_gr_date: date, days_since_gr: int) -> date:
    """The day ``days_since_gr`` was measured to -- the snapshot's reference date."""
    return last_gr_date + timedelta(days=days_since_gr)


__all__ = [
    "AGE_BANDS",
    "AGE_BAND_LABELS",
    "DEFAULT_DUE_MONTHS",
    "M3_TO_6",
    "M6_TO_12",
    "OVER_12M",
    "UP_TO_3M",
    "add_months",
    "band_of",
    "due_date",
    "is_outstanding",
    "reference_date",
]
