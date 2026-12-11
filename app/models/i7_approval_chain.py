"""The configurable I07 OAR approval chain: one row per step, ordered by ``position``.

No rows means "never configured": the code default (``OAR_APPROVAL_CHAIN``) applies, so an unconfigured
deployment behaves exactly as before. Saving replaces all rows in one transaction.
"""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class I7ApprovalChainStep(Base):
    __tablename__ = "i7_approval_chain_step"
    __table_args__ = (UniqueConstraint("role", name="uq_i7_approval_chain_step_role"),)

    position: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    role: Mapped[str] = mapped_column(String(64))
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
