"""The person behind a SAP user ID: one map, user ID -> name, for every screen.

SAP holds users as IDs -- RESB-USNAM (who created a reservation), EBAN-ERNAM
(who keyed a PR in), EKKO-ERNAM (who created a PO) -- such as ``KKUNDERU`` or
``5121286``, not names. Every screen that shows one of them takes the name
from here, so the same user reads the same everywhere on I08 and I13.

Two sources, in this order (user, 8 Dec 2026):

1. **UserDetailsSet** (``n_user_details``, SAP's second December 2026
   transport): SAP's own user master, one row per user -- USR21 -> ADRP, keyed
   on the ID (BNAME) all those fields hold. NAME_TEXT, else first and last
   name. The source for every name.
2. **The reservation extract's NAME_TEXT** (``n_resb.created_by_name``, the
   first December transport): only for a user UserDetailsSet does not name --
   a system older than the second transport, or a user it left out. Keyed by
   user, not by reservation; a user with more than one name there (renamed in
   SAP) gets the one on the most rows.

A user with no name in either is left out, and the screen keeps showing the ID.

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

#: SAP's user master, one row per user (UserDetailsSet).
_USER_DETAILS_QUERY = """
    SELECT user_id, full_name, first_name, last_name
    FROM n_user_details
    WHERE user_id <> ''
"""

#: The fallback: names the reservation extract carries beside RESB-USNAM.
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


def names_from_user_details(rows) -> dict[str, str]:
    """``(user ID, full name, first name, last name)`` rows -> user ID -> name.

    SAP's full name (NAME_TEXT) where it has one, else the first and last name
    joined. A row with neither is left out. Pure, for the tests."""
    names: dict[str, str] = {}
    for user_id, full, first, last in rows:
        key = _key(user_id)
        name = (full or "").strip() or " ".join(p for p in ((first or "").strip(), (last or "").strip()) if p)
        if key and name:
            names[key] = name
    return names


def _read(db: Session, query: str, what: str) -> list | None:
    """The rows of ``query``, or None when the view is not there to read.

    A view from before a transport has no such column (or no such view) at
    all; that is a system not caught up yet, not an outage."""
    try:
        return list(db.execute(text(query)))
    except DBAPIError as error:
        logger.info("SAP user names: %s not readable (%s)", what, error.__class__.__name__)
        db.rollback()
        return None


def load_all(db: Session) -> tuple[dict[str, str], bool]:
    """Every user ID -> name, UserDetailsSet first and the reservation
    extract's names for the users it lacks; and whether both were readable."""
    details = _read(db, _USER_DETAILS_QUERY, "n_user_details")
    reservations = _read(db, _QUERY, "n_resb")
    names = names_from([(r.created_by, r.created_by_name, r.n) for r in reservations or []])
    names.update(names_from_user_details([(r.user_id, r.full_name, r.first_name, r.last_name) for r in details or []]))
    return names, details is not None and reservations is not None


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
            len(names), time.monotonic() - started, "" if complete else " (n_user_details or n_resb unreadable)",
        )
    except Exception:  # noqa: BLE001 -- a failed load must never reach a request
        logger.exception("SAP user names: load failed; the SAP user ID is shown alone")
    finally:
        with _lock:
            _next_load_at = time.monotonic() + retry_in
            _loading = None
