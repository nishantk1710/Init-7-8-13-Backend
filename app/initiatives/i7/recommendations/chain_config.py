"""The admin-configured approval chains, stored in ``i7_approval_chain_step``.

Two chains, each replacing a hardcoded constant as the route its recommendations follow:

* ``oar``   -- OAR conversions (default ``OAR_APPROVAL_CHAIN``);
* ``stock`` -- ROP/Max stock items (default ``APPROVAL_CHAIN``), unless the policy document names a route for the
  item's criticality tier, which still wins.

The constants stay as the defaults for a database that has never been configured (and as the fallback if a stored
row is unreadable), so nothing changes until an admin saves a chain. The state machine in :mod:`workflow` is
untouched: it already takes the route as data.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import false, func, or_, select, true
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.initiatives.i7.recommendations.types import (
    APPROVAL_CHAIN,
    OAR_APPROVAL_CHAIN,
    ApprovalRole,
    LifecycleStatus,
)
from app.models.i7_approval_chain import I7ApprovalChainStep

logger = logging.getLogger(__name__)

OAR = "oar"
STOCK = "stock"

#: The roles an admin may put in each chain, and the default order.
DEFAULTS: dict[str, tuple[ApprovalRole, ...]] = {OAR: OAR_APPROVAL_CHAIN, STOCK: APPROVAL_CHAIN}

_IN_FLIGHT = (
    LifecycleStatus.PENDING_APPROVAL.value,
    LifecycleStatus.SENT_BACK.value,
    LifecycleStatus.HELD.value,
)


@dataclass(frozen=True)
class Chains:
    oar: tuple[ApprovalRole, ...] = OAR_APPROVAL_CHAIN
    stock: tuple[ApprovalRole, ...] | None = None
    """The admin-saved stock chain, or ``None`` when none is saved: the policy document's own default route then
    applies, exactly as before this was configurable."""


class ChainConfigError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def check_kind(kind: str) -> str:
    if kind not in DEFAULTS:
        raise ChainConfigError("APPROVAL_CHAIN_UNKNOWN", f"'{kind}' is not an approval chain.")
    return kind


def available_roles(kind: str) -> tuple[ApprovalRole, ...]:
    return DEFAULTS[check_kind(kind)]


def _latest_version(session: Session, kind: str) -> int | None:
    return session.scalar(select(func.max(I7ApprovalChainStep.version)).where(I7ApprovalChainStep.chain_key == kind))


def _stored(session: Session, kind: str) -> tuple[ApprovalRole, ...] | None:
    # The table comes from a migration that may not have run yet (migrations are applied on the App Service, not by
    # deploy). The approval routing sits under the main Recommendations lists, so a missing table must mean "use the
    # default chain", never an error page. Only that table's absence is tolerated, inside a savepoint so the caller's
    # transaction stays usable; every other database error still surfaces.
    try:
        with session.begin_nested():
            latest = _latest_version(session, kind)
            values = (
                []
                if latest is None
                else list(
                    session.scalars(
                        select(I7ApprovalChainStep.role)
                        .where(I7ApprovalChainStep.chain_key == kind, I7ApprovalChainStep.version == latest)
                        .order_by(I7ApprovalChainStep.position)
                    )
                )
            )
    except DBAPIError as exc:
        if I7ApprovalChainStep.__tablename__ not in str(exc):
            raise
        logger.warning("approval chain table is missing; using the default %s chain (has the migration run?)", kind)
        return None
    if not values:
        return None
    try:
        return tuple(ApprovalRole(v) for v in values)
    except ValueError:
        return None


def _load(session: Session, kind: str) -> tuple[ApprovalRole, ...]:
    return _stored(session, kind) or DEFAULTS[kind]


def load_chains(session: Session) -> Chains:
    """The chains in force: the OAR chain (stored, else the default) and the stock chain (stored, else ``None``)."""
    return Chains(oar=_load(session, OAR), stock=_stored(session, STOCK))


def load_chain(session: Session, kind: str) -> tuple[ApprovalRole, ...]:
    return _load(session, check_kind(kind))


def is_default(session: Session, kind: str) -> bool:
    return _latest_version(session, kind) is None


def validate_roles(kind: str, roles: list[str]) -> tuple[ApprovalRole, ...]:
    if not roles:
        raise ChainConfigError("APPROVAL_CHAIN_EMPTY", "The approval chain needs at least one approver.")
    allowed = {r.value for r in available_roles(kind)}
    seen: set[str] = set()
    for role in roles:
        if role not in allowed:
            raise ChainConfigError("APPROVAL_CHAIN_UNKNOWN_ROLE", f"'{role}' is not an available approver role.")
        if role in seen:
            raise ChainConfigError("APPROVAL_CHAIN_DUPLICATE_ROLE", f"'{role}' appears more than once in the chain.")
        seen.add(role)
    return tuple(ApprovalRole(r) for r in roles)


def _in_flight_count(session: Session, kind: str) -> int:
    from app.models.i7_recommendation import Recommendation
    from app.models.i7_reverse import ReverseConversionRequest

    if kind == OAR:
        recs = select(func.count()).select_from(Recommendation).where(
            Recommendation.is_oar == true(), Recommendation.status.in_(_IN_FLIGHT)
        )
        reqs = select(func.count()).select_from(ReverseConversionRequest).where(
            ReverseConversionRequest.status.in_(_IN_FLIGHT)
        )
        return int(session.scalar(recs) or 0) + int(session.scalar(reqs) or 0)
    # "Not OAR" as the rest of I07 writes it: SQL Server has no `IS 1` / `IS NOT 1`, so no is_(True)/is_not(True).
    recs = select(func.count()).select_from(Recommendation).where(
        or_(Recommendation.is_oar.is_(None), Recommendation.is_oar == false()),
        Recommendation.status.in_(_IN_FLIGHT),
    )
    return int(session.scalar(recs) or 0)


def save_chain(session: Session, kind: str, roles: list[str], actor_id: str) -> tuple[ApprovalRole, ...]:
    """Save a new version of one chain; earlier versions are kept. Does not commit.

    Refused while a request on that chain is mid-approval: each stores its position as an index into the chain, so
    reordering under it would move it to a different approver.
    """
    chain = validate_roles(kind, roles)
    if chain != _load(session, kind):
        waiting = _in_flight_count(session, kind)
        if waiting:
            raise ChainConfigError(
                "APPROVAL_CHAIN_IN_USE",
                f"{waiting} request(s) are still in the approval chain. Finish or return them before "
                "changing the approver chain.",
            )
    if chain == _load(session, kind) and not is_default(session, kind):
        return chain  # nothing changed: do not add a version for it
    version = (_latest_version(session, kind) or 0) + 1
    for position, role in enumerate(chain):
        session.add(
            I7ApprovalChainStep(
                chain_key=kind, version=version, position=position, role=role.value, updated_by=actor_id[:64]
            )
        )
    session.flush()
    return chain
