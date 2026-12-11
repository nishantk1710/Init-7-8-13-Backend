"""The configurable I07 approval chains, kept as an append-only history of versions.

Two chains: ``oar`` (OAR conversions) and ``stock`` (ROP/Max stock items). A save never edits or deletes: it writes
a new ``version`` of the chain (one row per step, ordered by ``position``), and the highest version of a chain is the
one in force. No rows for a key means "never configured": the code default applies, so an unconfigured deployment
behaves exactly as before.
"""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class I7ApprovalChainStep(Base):
    __tablename__ = "i7_approval_chain_step"
    __table_args__ = (UniqueConstraint("chain_key", "version", "role", name="uq_i7_approval_chain_step_version_role"),)

    chain_key: Mapped[str] = mapped_column(String(16), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    position: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    role: Mapped[str] = mapped_column(String(64))
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
