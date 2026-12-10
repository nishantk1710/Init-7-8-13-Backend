"""Newest-first ordering for the I13 lists, where it is done in Python.

The stored snapshot sorts in SQL (``SqlSnapshot._newest_first``); the
in-memory snapshot and the live paths sort here, the same way: dated rows
newest first, undated rows after them in the order they came.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date
from typing import TypeVar

T = TypeVar("T")


def newest_first(items: Iterable[T], date_of: Callable[[T], date | None]) -> list[T]:
    """``items`` by ``date_of`` descending, undated last. Stable, so equal
    dates keep their incoming order."""
    items = list(items)
    dated = [item for item in items if date_of(item) is not None]
    dated.sort(key=date_of, reverse=True)
    return dated + [item for item in items if date_of(item) is None]


def reservation_number_key(number: str | None) -> tuple[int, str] | None:
    """How a reservation number sorts: by length, then by its text -- for
    SAP's unpadded RSNUM that is numeric order (2044900 after 999999). Blank
    is ``None``. The stored snapshot sorts on the same two (``LEN``/``length``
    of the column, then the column)."""
    number = (number or "").strip()
    return (len(number), number) if number else None


def newest_reservation_first(items: Iterable[T], key: Callable[[T], object] = lambda item: item) -> list[T]:
    """Reservation ledger entries (or pairs holding one, via ``key``) by
    reservation number, newest (highest) first; items of one reservation
    keep their incoming order, and a line with no number comes last.

    The Reservations tab's order from 9 to 10 Dec 2026, and still how one
    created day is ordered (:func:`newest_created_first`). By requirement date
    (RESB-BDTER) its first 34 pages were SAP's own planning reservations at
    plant 1300, dated 2027 and with no CRDAT, USNAM or goods recipient."""
    items = list(items)
    numbered = [item for item in items if reservation_number_key(key(item).reservation_number) is not None]
    numbered.sort(key=lambda item: reservation_number_key(key(item).reservation_number), reverse=True)
    return numbered + [item for item in items if reservation_number_key(key(item).reservation_number) is None]


def newest_created_first(items: Iterable[T], key: Callable[[T], object] = lambda item: item) -> list[T]:
    """Reservation ledger entries (or pairs holding one, via ``key``) newest
    created (RESB-CRDAT) first; one created day by reservation number, newest
    first (:func:`newest_reservation_first`); no created date last.

    The Reservations tab's order since 10 Dec 2026 -- the stored snapshot
    sorts on ``d2`` the same way."""
    return newest_first(newest_reservation_first(items, key), lambda item: key(item).created_on)
