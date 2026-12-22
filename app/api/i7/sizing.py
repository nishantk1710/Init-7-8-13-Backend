"""The OAR sizing method over HTTP: which method is in force (read-only, Admin)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.core.security import Roles, require_roles
from app.initiatives.i7.policy.dev_fixtures import oar_sizing_policy
from app.schemas.i7.sizing import SizingMethodResponse

router = APIRouter(tags=["i7-sizing"])


@router.get(
    "/sizing-method",
    response_model=SizingMethodResponse,
    summary="The OAR sizing settings in force (Admin)",
    description="Read-only: the method that sizes OAR recommendations and its switches, from the deployment's settings.",
    dependencies=[Depends(require_roles(Roles.ADMIN))],
)
def get_sizing_method() -> SizingMethodResponse:
    policy = oar_sizing_policy()
    return SizingMethodResponse(
        method=policy.method,
        model_type=policy.model_type,
        shadow=policy.shadow,
        lightgbm_enabled=policy.lightgbm_enabled,
        order_cycle_months=policy.order_cycle_months,
    )
