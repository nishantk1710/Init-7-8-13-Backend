"""Request and response shapes for the sizing endpoints: the criticality review, the active method, the pending downgrades."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.initiatives.i7.recommendations.types import ApprovalRole


class CriticalityReviewRequest(BaseModel):
    """A reviewer's answer to a criticality review. Nothing is pre-selected and the comment is required."""

    model_config = ConfigDict(frozen=True)

    actor_role: ApprovalRole
    """The approval role the caller acts as; they must hold it (the token's roles) and it must be a step of this
    recommendation's route."""
    choice: Literal["NORMAL", "INSURANCE_MINIMUM"]
    comment: str = Field(min_length=1, max_length=1000)

    @field_validator("comment")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a comment is required")
        return value.strip()


class CriticalityReviewResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    recommendation_id: str
    status: str
    choice: str
    decided_by: str
    decided_at: datetime | None = None


class SizingMethodResponse(BaseModel):
    """The sizing settings in force (admin view)."""

    model_config = ConfigDict(frozen=True)

    method: str
    model_type: str
    shadow: bool
    lightgbm_enabled: bool
    donor_fallback_enabled: bool
    order_cycle_months: int
    insurance_min_rop: int
    insurance_min_max: int


class CriticalityDowngrade(BaseModel):
    """One criticality change the inventory team makes in SAP: a reviewer decided the part is not a production stopper."""

    model_config = ConfigDict(frozen=True)

    recommendation_id: str
    material: str
    plant: str
    description: str | None = None
    current_criticality: str | None = None
    recommended_criticality: str = "NORMAL"
    decided_by: str
    decided_at: datetime
    comment: str | None = None
    history_tier: str | None = None
    window_months: int | None = None
    issue_events: int | None = None


class CriticalityDowngradeList(BaseModel):
    model_config = ConfigDict(frozen=True)

    as_of: datetime | None = None
    """When the results behind this list were last rebuilt (the last pipeline run). The list is what that run saw, NOT live SAP: a
    criticality changed in SAP since then still shows until the next run."""
    items: list[CriticalityDowngrade]
    total: int
    page: int
    page_size: int
