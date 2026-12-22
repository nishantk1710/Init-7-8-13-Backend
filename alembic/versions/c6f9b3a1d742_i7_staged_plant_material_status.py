"""i7 staging: MARC.MMSTA (plant material status) on the staged material-plant

Revision ID: c6f9b3a1d742
Revises: b5e8a2d93f46
Create Date: 2026-12-22 10:00:00.000000

The OAR rule now needs MARC.MMSTA blank as well as the MRP type in (ND, PD). Staging carries MMSTA so the rule can read it. Additive: one nullable
column; existing rows read NULL, which is blank. The next staging run fills it. The downgrade drops it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c6f9b3a1d742"
down_revision: Union[str, Sequence[str], None] = "b5e8a2d93f46"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("i7_staged_material_plant", sa.Column("plant_material_status", sa.String(length=8), nullable=True))


def downgrade() -> None:
    op.drop_column("i7_staged_material_plant", "plant_material_status")
