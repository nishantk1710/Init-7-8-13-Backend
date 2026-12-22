"""MARC-MMSTA: a material's plant-specific status, read for the reservation assistant.

Ruling of 23 Dec 2026: a material with a plant-specific status in SAP (MMSTA
not blank, e.g. ``01`` blocked) **stays OAR** -- counts, dashboards and every
I13 screen are unchanged -- but the reservation assistant flags it as blocked
and creates no reservation for it until it is unblocked in SAP. Once SAP
clears the status, the next data refresh of MARC brings it back here.

MMSTD, the day the status takes effect, is not read: it is ``00000000`` on
every row seen so far.

MMSTA reaches ``n_marc.plant_material_status`` through SAP's December 2026
transport. A view built before that has no such column, and naming it would
fail the query, so :func:`plant_status` checks the column is there first and,
without it, reports every material as not blocked (logged once).
"""

from __future__ import annotations

import threading
import time
import weakref
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.core.logging import get_logger

logger = get_logger(__name__)

STATUS_COLUMN = "plant_material_status"
"""``n_marc``'s label for MARC-MMSTA (``app.shared.sap_normalise``)."""

#: How long a "column missing" answer is kept before the view is checked again;
#: a view rebuilt with the column is picked up within this. "Present" is kept
#: for the life of the engine: a view never loses the column.
_RECHECK_MISSING_SECONDS = 10 * 60

_lock = threading.Lock()
#: Engine -> (column present, when checked). Weak, so a test's throw-away
#: engine never answers for the next one.
_checked: weakref.WeakKeyDictionary[Engine, tuple[bool, float]] = weakref.WeakKeyDictionary()


def _resolve(bind: Any) -> tuple[Engine | None, Engine | Connection | None]:
    """(engine, what to inspect through) for a Session, Connection or Engine.

    A Session or Connection is inspected through its own connection: another
    one from the pool could end the caller's open transaction (it does on
    SQLite, whose in-memory pool hands back the same connection).
    """
    if isinstance(bind, Engine):
        return bind, bind
    if isinstance(bind, Connection):
        return bind.engine, bind
    if hasattr(bind, "connection") and hasattr(bind, "get_bind"):  # Session
        engine = bind.get_bind()
        return (engine if isinstance(engine, Engine) else None), bind.connection()
    return None, None


def status_column_available(bind: Any) -> bool:
    """Whether ``n_marc`` has the MMSTA column. Read-only; never raises."""
    engine, via = _resolve(bind)
    if engine is None or via is None:
        return False
    with _lock:
        known = _checked.get(engine)
    if known is not None and (known[0] or time.monotonic() - known[1] < _RECHECK_MISSING_SECONDS):
        return known[0]
    try:
        columns = {column["name"].lower() for column in inspect(via).get_columns("n_marc")}
    except SQLAlchemyError as error:
        logger.info("plant status: n_marc columns not readable (%s)", error.__class__.__name__)
        columns = set()
    present = STATUS_COLUMN in columns
    if not present and known is None:
        logger.warning(
            "plant status: n_marc has no %s (MARC-MMSTA) -- the assistant cannot flag blocked materials "
            "until the view is rebuilt with it",
            STATUS_COLUMN,
        )
    with _lock:
        _checked[engine] = (present, time.monotonic())
    return present


def plant_status(db: Any, material: str, plant: str) -> str | None:
    """MARC-MMSTA for one material at one plant, or ``None`` when it is blank,
    MARC has no row, or the column is not loaded. ``material`` is the
    normalised number, as ``app.assistant.router.route`` queries MARC with."""
    if not material or not plant or not status_column_available(db):
        return None
    try:
        rows = db.execute(
            text(
                f"SELECT {STATUS_COLUMN} AS status FROM n_marc "
                "WHERE material = :material AND plant = :plant"
            ),
            {"material": material, "plant": plant},
        ).fetchall()
    except DBAPIError as error:
        logger.info("plant status: n_marc not readable (%s)", error.__class__.__name__)
        db.rollback()
        return None
    codes = sorted({(row.status or "").strip() for row in rows} - {""})
    return codes[0] if codes else None


def blocked_message(material: str, plant: str, status: str) -> str:
    """What the assistant says about a blocked line, on the screen and on a refused submit."""
    return (
        f"{material} is blocked at plant {plant} in SAP (material status {status}). "
        "A reservation cannot be created through the assistant until it is unblocked in SAP; "
        "once unblocked, it shows here after the next data refresh."
    )


def clear_cache() -> None:
    """Forget every column check (tests)."""
    with _lock:
        _checked.clear()
