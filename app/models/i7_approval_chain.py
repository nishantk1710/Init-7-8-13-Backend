"""The configurable I07 approval chains: one row per step, ordered by ``position`` within a ``chain_key``.

Two chains: ``oar`` (OAR conversions) and ``stock`` (ROP/Max stock items). No rows for a key means "never
configured": the code default applies, so an unconfigured deployment behaves exactly as before. Saving replaces
all of one chain's rows in one transaction.
"""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class I7ApprovalChainStep(Base):
    __tablename__ = "i7_approval_chain_step"
    __table_args__ = (UniqueConstraint("chain_key", "role", name="uq_i7_approval_chain_step_key_role"),)

    chain_key: Mapped[str] = mapped_column(String(16), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    role: Mapped[str] = mapped_column(String(64))
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
