"""Admin configuration of the I07 approval chains.

Two chains: ``oar`` (Convert to OAR) and ``stock`` (ROP/Max stock items). GET returns the chain in force (the
latest saved version, else the code default) and the roles that can be added; POST saves a new version of it
(earlier ones are kept) and is an Admin action. The
approval workflow reads the stored chain on every request, so a saved change applies to the next submission with
no restart.
"""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.i7.actor import Actor, get_i7_actor
from app.api.i7.deps import get_session
from app.core.security import Roles, require_roles
from app.initiatives.i7.recommendations import chain_config
from app.schemas.i7.errors import conflict, not_found

router = APIRouter(tags=["i7-approval-chain"])


class ApprovalChainResponse(BaseModel):
    chain: list[str] = Field(description="Approver roles in approval order, first role first.")
    available_roles: list[str] = Field(description="Roles an admin may put in this chain.")
    is_default: bool = Field(description="True when no chain has been saved and the built-in default applies.")


class ApprovalChainUpdate(BaseModel):
    chain: list[str] = Field(description="The full chain, first role first. Replaces the stored one.")


def _kind(kind: str) -> str:
    try:
        return chain_config.check_kind(kind)
    except chain_config.ChainConfigError as exc:
        raise not_found(exc.code, exc.message) from exc


def _response(session: Session, kind: str) -> ApprovalChainResponse:
    return ApprovalChainResponse(
        chain=[r.value for r in chain_config.load_chain(session, kind)],
        available_roles=[r.value for r in chain_config.available_roles(kind)],
        is_default=chain_config.is_default(session, kind),
    )


@router.get(
    "/approval-chain/{kind}",
    response_model=ApprovalChainResponse,
    summary="A configured approval chain (kind: oar or stock)",
    responses={404: {"description": "Unknown chain"}},
)
def get_approval_chain(kind: str, session: Annotated[Session, Depends(get_session)]) -> ApprovalChainResponse:
    return _response(session, _kind(kind))


@router.post(
    "/approval-chain/{kind}",
    response_model=ApprovalChainResponse,
    summary="Save a new version of an approval chain (Admin; kind: oar or stock)",
    description="Appends a new version with the approver roles and their order; earlier versions are kept and the "
    "latest is in force. It applies at once, including to items already in approval: each keeps its pending approver "
    "where that role is still in the chain, otherwise moves to the next remaining one. 409 if the chain is empty, "
    "has a duplicate, or names a role that is not available. Calls no SAP API.",
    dependencies=[Depends(require_roles(Roles.ADMIN))],
    responses={404: {"description": "Unknown chain"}, 409: {"description": "Invalid chain"}},
)
def save_approval_chain(
    kind: str,
    body: ApprovalChainUpdate,
    session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(get_i7_actor)],
) -> ApprovalChainResponse:
    kind = _kind(kind)
    try:
        chain_config.save_chain(session, kind, body.chain, actor.id)
    except chain_config.ChainConfigError as exc:
        raise conflict(exc.code, exc.message) from exc
    session.commit()
    return _response(session, kind)
