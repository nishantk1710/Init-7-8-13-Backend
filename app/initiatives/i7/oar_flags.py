"""OAR / Non-OAR for every material-plant, by I07's own rule -- for the Criticality page's filter and column.

The verdict is :func:`app.initiatives.i7.policy.oar.current_oar_policy` applied to the MRP type MARC holds
(``n_marc.mrp_type``) and MMSTA (``n_marc.plant_material_status``): MRP type in ``Settings.i7_oar_mrp_types`` and MMSTA blank is OAR,
anything else -- a blank MRP type included -- is Non-OAR. Not the
Materials page's flag (that follows I13's setting) and nothing from the recommendations.

MARC is read once, in one plain query, and held for :data:`CACHE_SECONDS`: on Azure SQL the ``n_*`` views cannot be
filtered or paged efficiently per request.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.initiatives.i7.contracts.enums import ScopeDecision
from app.initiatives.i7.policy.oar import OarPolicy, PredicateField, current_oar_policy
from app.shared.plant_scope import sql_predicate

logger = get_logger(__name__)

#: How long a read is served before MARC is read again (the Materials list's interval).
CACHE_SECONDS = 10 * 60

_QUERY = f"""
    SELECT material, plant, mrp_type, plant_material_status
    FROM n_marc
    WHERE material <> '' AND plant <> '' AND {sql_predicate("plant")}
"""


@dataclass(frozen=True)
class _Attributes:
    """What I07's OAR predicates may read (:class:`PredicateField`). Only the MRP type and MMSTA are known here."""

    mrp_type: str | None
    plant_material_status: str | None = None
    mrp_controller: str | None = None
    material_status: str | None = None
    material_group: str | None = None


_KNOWN_FIELDS = frozenset({PredicateField.MRP_TYPE, PredicateField.PLANT_MATERIAL_STATUS})


def is_oar(policy: OarPolicy, mrp_type: str | None, plant_material_status: str | None = None) -> bool | None:
    """I07's OAR verdict for one MARC row (MRP type and MMSTA). ``None`` if the rule needs more than those to decide."""
    if any(predicate.field not in _KNOWN_FIELDS for predicate in policy.predicates):
        return None
    decision = policy.evaluate(
        _Attributes(
            mrp_type=(mrp_type or "").strip().upper() or None,
            plant_material_status=(plant_material_status or "").strip().upper() or None,
        )  # type: ignore[arg-type]
    )
    if decision is ScopeDecision.IN_SCOPE:
        return True
    if decision is ScopeDecision.OUT_OF_SCOPE:
        return False
    return None


_lock = threading.Lock()
_cached: dict[tuple[str, str], bool | None] | None = None
_expires_at = 0.0


def oar_flags(db: Session) -> dict[tuple[str, str], bool | None]:
    """``(material, plant) -> True (OAR) / False (Non-OAR) / None (cannot decide)`` for every MARC row."""
    global _cached, _expires_at
    with _lock:
        if _cached is not None and time.monotonic() < _expires_at:
            return _cached
        policy = current_oar_policy()
        if any(predicate.field not in _KNOWN_FIELDS for predicate in policy.predicates):
            logger.warning("I07's OAR rule reads more than the MRP type and MMSTA; OAR shows as unknown on the Criticality page.")
        found: dict[tuple[str, str], bool | None] = {}
        for material, plant, mrp_type, mmsta in db.execute(text(_QUERY)).all():
            found.setdefault(((material or "").strip(), (plant or "").strip()), is_oar(policy, mrp_type, mmsta))
        _cached, _expires_at = found, time.monotonic() + CACHE_SECONDS
        return found


def clear_cache() -> None:
    global _cached, _expires_at
    with _lock:
        _cached, _expires_at = None, 0.0
