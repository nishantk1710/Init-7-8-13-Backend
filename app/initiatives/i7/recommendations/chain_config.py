"""The admin-configured OAR approval chain, stored in ``i7_approval_chain_step``.

Replaces the hardcoded ``OAR_APPROVAL_CHAIN`` as the route OAR conversions follow. The constant stays as the
default for a database that has never been configured (and as the fallback if a stored row is unreadable), so
nothing changes until an admin saves a chain. The state machine in :mod:`workflow` is untouched: it already
takes the route as data.
"""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.initiatives.i7.recommendations.types import (
    OAR_APPROVAL_CHAIN,
    ApprovalRole,
    LifecycleStatus,
)
from app.models.i7_approval_chain import I7ApprovalChainStep

#: The roles an admin may put in the chain -- the four OAR approvers.
CONFIGURABLE_ROLES: tuple[ApprovalRole, ...] = OAR_APPROVAL_CHAIN

_IN_FLIGHT = (
    LifecycleStatus.PENDING_APPROVAL.value,
    LifecycleStatus.SENT_BACK.value,
    LifecycleStatus.HELD.value,
)


class ChainConfigError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def load_oar_chain(session: Session) -> tuple[ApprovalRole, ...]:
    """The configured chain in order, or the code default when none is stored."""
    values = list(session.scalars(select(I7ApprovalChainStep.role).order_by(I7ApprovalChainStep.position)))
    if not values:
        return OAR_APPROVAL_CHAIN
    try:
        return tuple(ApprovalRole(v) for v in values)
    except ValueError:
        return OAR_APPROVAL_CHAIN


def validate_roles(roles: list[str]) -> tuple[ApprovalRole, ...]:
    if not roles:
        raise ChainConfigError("APPROVAL_CHAIN_EMPTY", "The approval chain needs at least one approver.")
    allowed = {r.value for r in CONFIGURABLE_ROLES}
    seen: set[str] = set()
    for role in roles:
        if role not in allowed:
            raise ChainConfigError("APPROVAL_CHAIN_UNKNOWN_ROLE", f"'{role}' is not an available approver role.")
        if role in seen:
            raise ChainConfigError("APPROVAL_CHAIN_DUPLICATE_ROLE", f"'{role}' appears more than once in the chain.")
        seen.add(role)
    return tuple(ApprovalRole(r) for r in roles)


def _in_flight_count(session: Session) -> int:
    # Imported here: models import nothing from this package, but keeps module import light.
    from sqlalchemy import func

    from app.models.i7_recommendation import Recommendation
    from app.models.i7_reverse import ReverseConversionRequest

    recs = session.scalar(
        select(func.count()).select_from(Recommendation).where(
            Recommendation.is_oar.is_(True), Recommendation.status.in_(_IN_FLIGHT)
        )
    )
    reqs = session.scalar(
        select(func.count()).select_from(ReverseConversionRequest).where(
            ReverseConversionRequest.status.in_(_IN_FLIGHT)
        )
    )
    return int(recs or 0) + int(reqs or 0)


def save_oar_chain(session: Session, roles: list[str], actor_id: str) -> tuple[ApprovalRole, ...]:
    """Replace the stored chain. Does not commit.

    Refused while an OAR recommendation or conversion request is mid-approval: each stores its position as an
    index into the chain, so reordering under it would move it to a different approver.
    """
    chain = validate_roles(roles)
    if tuple(chain) != load_oar_chain(session):
        waiting = _in_flight_count(session)
        if waiting:
            raise ChainConfigError(
                "APPROVAL_CHAIN_IN_USE",
                f"{waiting} OAR request(s) are still in the approval chain. Finish or return them before "
                "changing the approver chain.",
            )
    session.execute(delete(I7ApprovalChainStep))
    session.flush()
    for position, role in enumerate(chain):
        session.add(I7ApprovalChainStep(position=position, role=role.value, updated_by=actor_id[:64]))
    session.flush()
    return chain
