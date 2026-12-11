"""i7 configurable approval chains (OAR and stock item)

Revision ID: a1c4e7d92b36
Revises: e5b1c7d9a2f4
Create Date: 2026-12-11 10:00:00.000000

New table only. Empty means "use the code default", so nothing changes until an admin saves a chain.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a1c4e7d92b36"
down_revision: Union[str, Sequence[str], None] = "e5b1c7d9a2f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "i7_approval_chain_step",
        sa.Column("chain_key", sa.String(length=16), nullable=False),
        sa.Column("position", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("role", sa.String(length=64), nullable=False),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("chain_key", "position"),
        sa.UniqueConstraint("chain_key", "role", name="uq_i7_approval_chain_step_key_role"),
    )


def downgrade() -> None:
    op.drop_table("i7_approval_chain_step")
