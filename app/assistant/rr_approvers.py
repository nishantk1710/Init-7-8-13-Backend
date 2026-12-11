"""Who SAP lists as a department's approver at a level (ZMM_RESAPPR, ``n_zmm_resappr``).

The approval matrix: approver (SAP user), level 1-4, department, company code; validity
blank on every QA row, which means always valid. No value limits -- the levels a line
needs come from ``app.assistant.rr_approval``'s bands.

**Listed, not certain.** On QA (11 Dec 2026, approvals since 2025) only 41% of level-1
approvals, 43% of level-2 and 24% of level-3 were by someone this table lists for that
department and level. So a screen says "approvers listed in SAP", never "waiting on X".

409 rows, read once an hour into memory, like :mod:`app.shared.sap_user_names` -- never
per request. Unreadable (a system before the December transport): nobody is listed, and
another read is tried after ten minutes.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import date

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.shared.sap_user_names import name_for

logger = logging.getLogger(__name__)

CACHE_SECONDS = 60 * 60
RETRY_SECONDS = 10 * 60

_QUERY = text(
    "SELECT approver, approval_level, department_code, company_code, valid_from, valid_to FROM n_zmm_resappr"
)


@dataclass(frozen=True)
class _Row:
    approver: str
    level: int
    department: str
    company_code: str
    valid_from: str
    valid_to: str


@dataclass(frozen=True)
class Approver:
    user_id: str
    name: str | None


_lock = threading.Lock()
_rows: list[_Row] = []
_next_load_at = 0.0


def _clean(value) -> str:  # noqa: ANN001
    return ("" if value is None else str(value)).strip()


def _load(db: Session) -> list[_Row] | None:
    try:
        found = db.execute(_QUERY).all()
    except DBAPIError as error:
        logger.info("RR approvers: n_zmm_resappr not readable (%s)", error.__class__.__name__)
        return None
    rows = []
    for r in found:
        try:
            level = int(_clean(r.approval_level))
        except ValueError:
            continue
        approver = _clean(r.approver).upper()
        if approver:
            rows.append(
                _Row(approver, level, _clean(r.department_code), _clean(r.company_code), _clean(r.valid_from), _clean(r.valid_to))
            )
    return rows


def _matrix(db: Session) -> list[_Row]:
    global _rows, _next_load_at
    with _lock:
        if time.monotonic() < _next_load_at:
            return _rows
    loaded = _load(db)
    with _lock:
        if loaded is None:
            _next_load_at = time.monotonic() + RETRY_SECONDS
        else:
            _rows = loaded
            _next_load_at = time.monotonic() + CACHE_SECONDS
        return _rows


def company_codes(raw: str) -> dict[str, str]:
    """``"1300:1000,1500:1050"`` -> plant -> company code. Malformed pairs are skipped."""
    found: dict[str, str] = {}
    for pair in (raw or "").split(","):
        plant, sep, code = pair.partition(":")
        if sep and plant.strip() and code.strip():
            found[plant.strip()] = code.strip()
    return found


def approvers_for(
    db: Session, *, department: str | None, level: int | None, plant: str | None, today: date, settings=None
) -> list[Approver]:
    """The approvers ZMM_RESAPPR lists for this department at this level, today. Empty
    when there is no department or level, or the table lists nobody."""
    if not department or not level:
        return []
    settings = settings or get_settings()
    company = company_codes(settings.assistant_rr_plant_company_codes).get((plant or "").strip())
    day = today.isoformat()
    seen: list[str] = []
    for row in _matrix(db):
        if row.department != department.strip() or row.level != level:
            continue
        if company and row.company_code and row.company_code != company:
            continue
        if (row.valid_from and row.valid_from > day) or (row.valid_to and row.valid_to < day):
            continue
        if row.approver not in seen:
            seen.append(row.approver)
    return [Approver(user_id, name_for(user_id)) for user_id in seen]


def clear_cache() -> None:
    """For tests."""
    global _rows, _next_load_at
    with _lock:
        _rows = []
        _next_load_at = 0.0
