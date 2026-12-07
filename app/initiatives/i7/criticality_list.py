"""The Criticality page's rows: the Materials page's own list, plus each row's criticality from MARC.

**Rows, stock, unit and description are not computed here.** They come from :mod:`app.shared.materials_list` -- the
list the More -> Materials page serves -- so a material shows the same stock on hand (MARD unrestricted, as I13 reads
it), unit and name on both pages, and materials flagged for deletion in SAP are left out of both. This module only
reads that list; it changes nothing in it.

What it adds, per row:

* the **criticality**, read from MARC's ``MAABC`` (code) and ``TMABC`` (text) by
  :func:`app.core.criticality.parse_abc_indicator` -- blank in both is NORMAL, an unrecognised code is no tier;
* **OAR / Non-OAR** by I07's own rule, :func:`app.initiatives.i7.policy.oar.current_oar_policy` (MARC ``DISMM`` in
  ``Settings.i7_oar_mrp_types``, blank is not OAR) -- not the Materials page's flag, which follows I13's setting, and
  nothing from the recommendations.

MARC is read once, in one plain query, and held for :data:`CACHE_SECONDS` -- the same shape as the Materials list,
because on Azure SQL the ``n_*`` views cannot be filtered or paged efficiently per request.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.criticality import CriticalityTier, parse_abc_indicator
from app.core.logging import get_logger
from app.initiatives.i7.contracts.enums import ScopeDecision
from app.initiatives.i7.policy.oar import OarPolicy, PredicateField, current_oar_policy
from app.shared.plant_scope import sql_predicate

logger = get_logger(__name__)

#: How long a read of MARC's criticality is served before it is read again (the Materials list uses the same).
CACHE_SECONDS = 10 * 60

_QUERY = f"""
    SELECT material, plant, abc_indicator, abc_indicator_text, mrp_type
    FROM n_marc
    WHERE material <> '' AND plant <> '' AND {sql_predicate("plant")}
"""


class CriticalityNotLoaded(Exception):
    """MARC has no ``MAABC`` / ``TMABC`` columns in this delivery."""


@dataclass(frozen=True)
class Entry:
    #: ``None`` when MARC carries a code the platform does not recognise.
    tier: CriticalityTier | None
    #: MAABC as delivered, ``None`` when blank.
    code: str | None
    #: Both MAABC and TMABC were blank, so the tier is NORMAL by VZI's rule.
    blank_in_sap: bool
    #: OAR by I07's rule; ``None`` when that rule cannot decide from MARC alone.
    oar: bool | None = None


@dataclass(frozen=True)
class _Attributes:
    """What I07's OAR predicates may read (:class:`PredicateField`). Only the MRP type is known here."""

    mrp_type: str | None
    mrp_controller: str | None = None
    material_status: str | None = None
    material_group: str | None = None


def is_oar(policy: OarPolicy, mrp_type: str | None) -> bool | None:
    """I07's OAR verdict for one MARC MRP type. ``None`` if the rule needs more than the MRP type to decide."""
    if any(predicate.field is not PredicateField.MRP_TYPE for predicate in policy.predicates):
        return None
    decision = policy.evaluate(_Attributes(mrp_type=(mrp_type or "").strip().upper() or None))  # type: ignore[arg-type]
    if decision is ScopeDecision.IN_SCOPE:
        return True
    if decision is ScopeDecision.OUT_OF_SCOPE:
        return False
    return None


_lock = threading.Lock()
_cached: dict[tuple[str, str], Entry] | None = None
_expires_at = 0.0


def entries(db: Session) -> dict[tuple[str, str], Entry]:
    """``(material, plant) -> Entry`` for every MARC row at the platform's plants."""
    global _cached, _expires_at
    with _lock:
        if _cached is not None and time.monotonic() < _expires_at:
            return _cached
        built = _read(db)
        _cached, _expires_at = built, time.monotonic() + CACHE_SECONDS
        return built


def clear_cache() -> None:
    global _cached, _expires_at
    with _lock:
        _cached, _expires_at = None, 0.0


def _read(db: Session) -> dict[tuple[str, str], Entry]:
    try:
        columns = {column["name"] for column in inspect(db.get_bind()).get_columns("n_marc")}
    except SQLAlchemyError:
        columns = set()
    if not {"abc_indicator", "abc_indicator_text"} <= columns:
        raise CriticalityNotLoaded("The MARC data has no MAABC / TMABC columns.")
    if "mrp_type" not in columns:
        raise CriticalityNotLoaded("The MARC data has no MRP type (DISMM) column.")
    policy = current_oar_policy()
    if any(predicate.field is not PredicateField.MRP_TYPE for predicate in policy.predicates):
        logger.warning("I07's OAR rule reads more than the MRP type; the Criticality page shows OAR as unknown.")
    found: dict[tuple[str, str], Entry] = {}
    for material, plant, code, label, mrp_type in db.execute(text(_QUERY)).all():
        clean_code = (code or "").strip().upper() or None
        clean_label = (label or "").strip() or None
        found.setdefault(
            ((material or "").strip(), (plant or "").strip()),
            Entry(
                tier=parse_abc_indicator(clean_code, clean_label),
                code=clean_code,
                blank_in_sap=clean_code is None and clean_label is None,
                oar=is_oar(policy, mrp_type),
            ),
        )
    return found
