"""Admin configuration of the I07 OAR approval chain.

GET returns the chain in force (the stored one, else the code default) and the roles that can be added.
PUT replaces it. Saving is an Admin action; the approval workflow reads the stored chain on every request, so
a saved change applies to the next submission with no restart.
"""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.i7.actor import Actor, get_i7_actor
from app.api.i7.deps import get_session
from app.core.security import Roles, require_roles
from app.initiatives.i7.recommendations import chain_config
from app.schemas.i7.errors import conflict

router = APIRouter(tags=["i7-approval-chain"])


class ApprovalChainResponse(BaseModel):
    chain: list[str] = Field(description="Approver roles in approval order, first role first.")
    available_roles: list[str] = Field(description="Roles an admin may add to the chain.")
    is_default: bool = Field(description="True when no chain has been saved and the built-in default applies.")


class ApprovalChainUpdate(BaseModel):
    chain: list[str] = Field(description="The full chain, first role first. Replaces the stored one.")


def _response(session: Session) -> ApprovalChainResponse:
    from sqlalchemy import func, select

    from app.models.i7_approval_chain import I7ApprovalChainStep

    stored = session.scalar(select(func.count()).select_from(I7ApprovalChainStep)) or 0
    return ApprovalChainResponse(
        chain=[r.value for r in chain_config.load_oar_chain(session)],
        available_roles=[r.value for r in chain_config.CONFIGURABLE_ROLES],
        is_default=stored == 0,
    )


@router.get(
    "/approval-chain",
    response_model=ApprovalChainResponse,
    summary="The configured OAR approval chain",
)
def get_approval_chain(session: Annotated[Session, Depends(get_session)]) -> ApprovalChainResponse:
    return _response(session)


@router.put(
    "/approval-chain",
    response_model=ApprovalChainResponse,
    summary="Replace the OAR approval chain (Admin)",
    description="Sets the approver roles and their order. 409 if an OAR request is mid-approval, or the chain is "
    "empty, has a duplicate, or names a role that is not available. Calls no SAP API.",
    dependencies=[Depends(require_roles(Roles.ADMIN))],
    responses={409: {"description": "Invalid chain, or OAR requests are still in approval"}},
)
def put_approval_chain(
    body: ApprovalChainUpdate,
    session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(get_i7_actor)],
) -> ApprovalChainResponse:
    try:
        chain_config.save_oar_chain(session, body.chain, actor.id)
    except chain_config.ChainConfigError as exc:
        raise conflict(exc.code, exc.message) from exc
    session.commit()
    return _response(session)
