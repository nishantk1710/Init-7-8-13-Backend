"""MRP type and base unit for screens and exports that list material numbers.

Two facts the I13 lists did not carry (UAT, 3 Dec 2026):

- **MRP type** (MARC-DISMM) per material and plant -- ``ND`` or ``PD`` on an
  OAR position, so an export can tell the two apart;
- **base unit** (MARA-MEINS) per material -- the unit stock on hand is counted
  in (MARD-LABST is held in the base unit).

Loaded whole on a background thread and served from memory, like
:mod:`app.shared.material_names` and for the same reason: a per-request lookup
against the ``n_marc`` / ``n_mara`` views would cost every page a query. Both
are small (tens of thousands of short rows at the two in-scope plants). A
request never waits: until the first load finishes the facts are left empty
and the screens and exports show blanks.

Filled on any response row that has the field and leaves it empty: a row with
a unit of its own (a reservation's RESB-MEINS) keeps it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.initiatives.i8.material_number import normalise
from app.shared.plant_scope import sql_predicate

logger = get_logger(__name__)

#: How long a loaded list is trusted before it is read again.
CACHE_SECONDS = 6 * 60 * 60

#: How soon a load that could not read every source is tried again.
RETRY_SECONDS = 10 * 60

_MARC_QUERY = f"""
    SELECT material, plant, mrp_type
    FROM n_marc
    WHERE material <> '' AND plant <> '' AND {sql_predicate("plant")}
"""

_MARA_QUERY = """
    SELECT material, base_unit_of_measure
    FROM n_mara
    WHERE material <> '' AND base_unit_of_measure <> ''
"""

_lock = threading.Lock()
_mrp_types: dict[tuple[str, str], str] = {}
_units: dict[str, str] = {}
_next_load_at = 0.0
_loading: threading.Thread | None = None


def mrp_type(material: str | None, plant: str | None) -> str | None:
    """MARC-DISMM for the pair, or None when not loaded / no MARC row / blank."""
    _ensure_loading()
    key = normalise(material)
    if not key or not plant:
        return None
    with _lock:
        return _mrp_types.get((key, plant.strip()))


def base_unit(material: str | None) -> str | None:
    """MARA-MEINS for the material, or None when not loaded / not held."""
    _ensure_loading()
    key = normalise(material)
    if not key:
        return None
    with _lock:
        return _units.get(key)


def attach_material_facts(rows: Sequence[Any], *, field: str = "material") -> Sequence[Any]:
    """Set ``mrp_type`` and an empty ``unit`` on each row that has the field."""
    for row in rows:
        material = getattr(row, field, None)
        if hasattr(row, "mrp_type"):
            row.mrp_type = mrp_type(material, getattr(row, "plant", None))
        if hasattr(row, "unit") and not getattr(row, "unit"):
            row.unit = base_unit(material)
    return rows


def load_all(db: Session) -> tuple[dict[tuple[str, str], str], dict[str, str], bool]:
    """Every MRP type and unit the views hold, and whether both were readable."""
    mrp_types: dict[tuple[str, str], str] = {}
    units: dict[str, str] = {}
    complete = True
    try:
        for r in db.execute(text(_MARC_QUERY)):
            key = normalise(r.material)
            value = (r.mrp_type or "").strip()
            if key and value:
                mrp_types[(key, (r.plant or "").strip())] = value
    except DBAPIError as error:
        logger.info("material facts: n_marc not readable (%s)", error.__class__.__name__)
        db.rollback()
        complete = False
    try:
        for r in db.execute(text(_MARA_QUERY)):
            key = normalise(r.material)
            value = (r.base_unit_of_measure or "").strip()
            # The first non-blank MEINS, as the Materials page takes it.
            if key and value and key not in units:
                units[key] = value
    except DBAPIError as error:
        logger.info("material facts: n_mara not readable (%s)", error.__class__.__name__)
        db.rollback()
        complete = False
    return mrp_types, units, complete


def start_loading() -> None:
    """Start a background load now if none is loaded or running. For start-up."""
    _ensure_loading()


def wait_for_load(timeout: float | None = None) -> None:
    """Block until a running background load ends. For start-up and tests."""
    with _lock:
        loading = _loading
    if loading is not None:
        loading.join(timeout)


def set_for_tests(mrp_types: dict[tuple[str, str], str], units: dict[str, str]) -> None:
    """For tests: serve these facts and do not load from the database."""
    global _mrp_types, _units, _next_load_at
    wait_for_load()
    with _lock:
        _mrp_types = {(normalise(m), p): v for (m, p), v in mrp_types.items()}
        _units = {normalise(m): v for m, v in units.items()}
        _next_load_at = float("inf")


def clear_cache() -> None:
    """For tests: forget the facts, so the next call loads again."""
    global _mrp_types, _units, _next_load_at
    wait_for_load()
    with _lock:
        _mrp_types = {}
        _units = {}
        _next_load_at = 0.0


def _ensure_loading() -> None:
    global _loading
    with _lock:
        if time.monotonic() < _next_load_at or _loading is not None:
            return
        _loading = threading.Thread(target=_load, name="material-facts", daemon=True)
        _loading.start()


def _load() -> None:
    global _mrp_types, _units, _next_load_at, _loading
    # Imported here: the session factory reads settings, which tests and
    # scripts may set after this module is imported.
    from app.core.db import get_sessionmaker

    started = time.monotonic()
    retry_in: float = RETRY_SECONDS
    try:
        with get_sessionmaker()() as db:
            mrp_types, units, complete = load_all(db)
        with _lock:
            # Keep the previous facts rather than replacing them with nothing.
            if mrp_types or not _mrp_types:
                _mrp_types = mrp_types
            if units or not _units:
                _units = units
        retry_in = CACHE_SECONDS if complete else RETRY_SECONDS
        logger.info(
            "material facts: %d MRP types, %d units loaded in %.1fs%s",
            len(mrp_types), len(units), time.monotonic() - started,
            "" if complete else " (a source was unreadable)",
        )
    except Exception:  # noqa: BLE001 -- a failed load must never reach a request
        logger.exception("material facts: load failed; MRP type and unit left blank")
    finally:
        with _lock:
            _next_load_at = time.monotonic() + retry_in
            _loading = None
