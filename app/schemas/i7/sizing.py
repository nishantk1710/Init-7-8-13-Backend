"""Response shape for the sizing endpoint: the active method."""

from pydantic import BaseModel, ConfigDict


class SizingMethodResponse(BaseModel):
    """The sizing settings in force (admin view)."""

    model_config = ConfigDict(frozen=True)

    method: str
    model_type: str
    shadow: bool
    lightgbm_enabled: bool
    order_cycle_months: int
