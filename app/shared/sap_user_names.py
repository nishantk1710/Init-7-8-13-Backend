"""The person behind a SAP user ID, as SAP names them on the reservation.

RESB-USNAM (``n_resb.created_by``) is the SAP user who created a reservation:
an ID such as ``KKUNDERU`` or ``5121286``, not a name. SAP's December 2026
transport added the same user's full name to the reservation extract (RESB
NAME_TEXT, ``n_resb.created_by_name``): SAP's own lookup of the user in its
user master. This module collects those pairs into one map, user ID -> name,
so a screen can show a name where it has only the ID.

Keyed by user, not by reservation: a reservation loaded before SAP sent
NAME_TEXT has the ID but no name, and takes the name the same user carries on
any other reservation. A user with more than one name (renamed in SAP) gets
the one on the most rows. A user with no name anywhere is left out, and the
screen keeps showing the ID.

Loaded on a background thread and served from memory, like
:mod:`app.shared.material_facts`: ``n_resb`` is a view over a large table, so
it is read once per load, never per request. The map is small (one entry per
SAP user who created a reservation). A request never waits: until the first
load finishes, no names are filled in.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.logging import get_logger

logger = get_logger(__name__)

#: How long a loaded map is trusted before it is read again. An hour, so the
#: names a sync brings in (a first load of the reservations) show the same day.
CACHE_SECONDS = 60 * 60

#: How soon a load that could not read the view is tried again.
RETRY_SECONDS = 10 * 60

_QUERY = """
    SELECT created_by, created_by_name, COUNT(*) AS n
    FROM n_resb
    WHERE created_by <> '' AND created_by_name <> ''
    GROUP BY created_by, created_by_name
"""

_lock = threading.Lock()
_names: dict[str, str] = {}
_next_load_at = 0.0
_loading: threading.Thread | None = None


def _key(user_id: str | None) -> str:
    return (user_id or "").strip().upper()


def name_for(user_id: str | None) -> str | None:
    """The name SAP gives this user ID, or None when not loaded / not known."""
    _ensure_loading()
    key = _key(user_id)
    if not key:
        return None
    with _lock:
        return _names.get(key)


def attach_sap_user_names(rows: Sequence[Any]) -> Sequence[Any]:
    """Set ``created_by_name`` from ``created_by`` on each row that has both fields."""
    for row in rows:
        if hasattr(row, "created_by") and hasattr(row, "created_by_name"):
            row.created_by_name = name_for(getattr(row, "created_by"))
    return rows


def names_from(rows) -> dict[str, str]:
    """``(user ID, name, rows)`` triples -> user ID -> the name on the most rows.

    A tie goes to the name that sorts first, so a load gives the same answer
    every time. Pure, for the tests."""
    counts: dict[str, Counter[str]] = {}
    for user_id, name, n in rows:
        key = _key(user_id)
        value = (name or "").strip()
        if key and value:
            counts.setdefault(key, Counter())[value] += int(n or 0)
    return {key: min(c, key=lambda name: (-c[name], name)) for key, c in counts.items()}


def load_all(db: Session) -> tuple[dict[str, str], bool]:
    """Every user ID -> name the reservation view holds, and whether it was readable."""
    try:
        rows = [(r.created_by, r.created_by_name, r.n) for r in db.execute(text(_QUERY))]
    except DBAPIError as error:
        # An extract without the columns: the view has them as NULL, but an
        # older view (built before the transport) has no such column at all.
        logger.info("SAP user names: n_resb not readable (%s)", error.__class__.__name__)
        db.rollback()
        return {}, False
    return names_from(rows), True


def start_loading() -> None:
    """Start a background load now if none is loaded or running. For start-up."""
    _ensure_loading()


def wait_for_load(timeout: float | None = None) -> None:
    """Block until a running background load ends. For start-up and tests."""
    with _lock:
        loading = _loading
    if loading is not None:
        loading.join(timeout)


def set_for_tests(names: dict[str, str]) -> None:
    """For tests: serve these names and do not load from the database."""
    global _names, _next_load_at
    wait_for_load()
    with _lock:
        _names = {_key(k): v for k, v in names.items()}
        _next_load_at = float("inf")


def clear_cache() -> None:
    """For tests: forget the names, so the next call loads again."""
    global _names, _next_load_at
    wait_for_load()
    with _lock:
        _names = {}
        _next_load_at = 0.0


def _ensure_loading() -> None:
    global _loading
    with _lock:
        if time.monotonic() < _next_load_at or _loading is not None:
            return
        _loading = threading.Thread(target=_load, name="sap-user-names", daemon=True)
        _loading.start()


def _load() -> None:
    global _names, _next_load_at, _loading
    # Imported here: the session factory reads settings, which tests and
    # scripts may set after this module is imported.
    from app.core.db import get_sessionmaker

    started = time.monotonic()
    retry_in: float = RETRY_SECONDS
    try:
        with get_sessionmaker()() as db:
            names, complete = load_all(db)
        with _lock:
            # Keep the previous names rather than replacing them with nothing.
            if names or not _names:
                _names = names
        retry_in = CACHE_SECONDS if complete else RETRY_SECONDS
        logger.info(
            "SAP user names: %d loaded in %.1fs%s",
            len(names), time.monotonic() - started, "" if complete else " (n_resb unreadable)",
        )
    except Exception:  # noqa: BLE001 -- a failed load must never reach a request
        logger.exception("SAP user names: load failed; the SAP user ID is shown alone")
    finally:
        with _lock:
            _next_load_at = time.monotonic() + retry_in
            _loading = None
