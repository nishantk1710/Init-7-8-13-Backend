"""i7 recommendation: superseded rows keep their status and say what replaced them

Revision ID: f3c9e5a71b24
Revises: e2b8d4f60a13
Create Date: 2026-12-24 10:00:00.000000

Switching the OAR sizing method away and back leaves an untouched row of the other method on top of the one now selected. It
steps aside as a SUPERSEDED row instead of being deleted (docs/i07_oar_sizing_methods.md, section 20). These two nullable
columns record what it was and what replaced it, so it can be made current again. ``status`` is a 32-character string, so
SUPERSEDED needs no schema change. Additive only; the downgrade drops them.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f3c9e5a71b24"
down_revision: Union[str, Sequence[str], None] = "e2b8d4f60a13"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("i7_recommendation", sa.Column("superseded_by_id", sa.Integer(), nullable=True))
    op.add_column("i7_recommendation", sa.Column("status_before_supersede", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("i7_recommendation", "status_before_supersede")
    op.drop_column("i7_recommendation", "superseded_by_id")
