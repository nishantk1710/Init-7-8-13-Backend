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

from sqlalchemy import func, select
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


def _in_flight_recommendations():
    """The recommendations currently somewhere in an approval chain (any kind: the caller decides which routes
    changed). Written the way the rest of I07 does: no ``IS 1`` (SQL Server rejects it)."""
    from app.models.i7_recommendation import Recommendation

    return select(Recommendation).where(Recommendation.status.in_(_IN_FLIGHT))


def _in_flight_requests():
    from app.models.i7_reverse import ReverseConversionRequest

    return select(ReverseConversionRequest).where(ReverseConversionRequest.status.in_(_IN_FLIGHT))


def remap_index(old_route: tuple[ApprovalRole, ...], new_route: tuple[ApprovalRole, ...], index: int) -> int:
    """Where an item waiting at ``old_route[index]`` waits once the route is ``new_route``.

    * the same role stays pending, at its new position;
    * if that role was removed, the next role after it in the old order that is still in the chain takes over
      (the steps between them are gone, so nothing else is owed);
    * if nothing after it remains, the last role of the new chain does. An item never jumps straight to approved
      just because the approvers it was waiting on were removed.
    """
    if not new_route:
        return 0
    if index >= len(old_route):
        return min(index, len(new_route) - 1)
    pending = old_route[index]
    if pending in new_route:
        return new_route.index(pending)
    for later in old_route[index + 1 :]:
        if later in new_route:
            return new_route.index(later)
    return len(new_route) - 1


def _apply_to_in_flight(session: Session, before: Chains, after: Chains) -> int:
    """Move every item already in approval onto its new route. Returns how many moved. Does not commit."""
    from app.initiatives.i7.policy import PolicyDocument
    from app.initiatives.i7.recommendations import routing

    policy = PolicyDocument()
    moved = 0
    for rec in session.scalars(_in_flight_recommendations()):
        old = routing.route_for(rec.is_oar, rec.criticality, policy, before)
        new = routing.route_for(rec.is_oar, rec.criticality, policy, after)
        if old == new:
            continue
        index = remap_index(old, new, rec.chain_index)
        if index != rec.chain_index:
            rec.chain_index = index
        moved += 1
    for request in session.scalars(_in_flight_requests()):
        old, new = before.oar, after.oar
        if old == new:
            continue
        index = remap_index(old, new, request.chain_index)
        request.chain_index = index
        request.pending_role = new[index].value  # the list reads this text, not the index
        moved += 1
    return moved


def save_chain(session: Session, kind: str, roles: list[str], actor_id: str) -> tuple[ApprovalRole, ...]:
    """Save a new version of one chain; earlier versions are kept. Does not commit.

    The new chain applies at once, including to items already in approval: each keeps its pending approver where
    that role is still in the chain, and otherwise moves to the next remaining one (see :func:`remap_index`).
    """
    chain = validate_roles(kind, roles)
    if chain == _load(session, kind) and not is_default(session, kind):
        return chain  # nothing changed: do not add a version for it
    before = load_chains(session)
    version = (_latest_version(session, kind) or 0) + 1
    for position, role in enumerate(chain):
        session.add(
            I7ApprovalChainStep(
                chain_key=kind, version=version, position=position, role=role.value, updated_by=actor_id[:64]
            )
        )
    session.flush()
    _apply_to_in_flight(session, before, load_chains(session))
    session.flush()
    return chain
