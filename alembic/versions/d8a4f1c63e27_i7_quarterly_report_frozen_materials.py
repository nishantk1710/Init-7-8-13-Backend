"""i7 quarterly report: keep the final report's material lists with it

Revision ID: d8a4f1c63e27
Revises: e2d7a4c81b95
Create Date: 2026-12-08 18:00:00.000000

Additive only.

* ``i7_quarterly_report.materials_frozen_at`` (nullable): when the final report's material lists were saved with it.
  Existing reports keep NULL, and their lists stay live as before.
* ``i7_quarterly_report_material``: every recommendation of the final report as it stood at the quarter's end, so the
  report page, its PDF and its Excel export no longer change after the quarter has closed.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d8a4f1c63e27"
down_revision: Union[str, Sequence[str], None] = "e2d7a4c81b95"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

REPORT = "i7_quarterly_report"
TABLE = "i7_quarterly_report_material"
INDEX = "ix_i7_quarterly_report_material_quarter_generated"


def upgrade() -> None:
    with op.batch_alter_table(REPORT) as batch:
        batch.add_column(sa.Column("materials_frozen_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("quarter", sa.String(length=16), nullable=False),
        sa.Column("recommendation_row_id", sa.Integer(), nullable=False),
        sa.Column("sap_material_number", sa.String(length=40), nullable=False),
        sa.Column("sap_plant_code", sa.String(length=8), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status_at_period_end", sa.String(length=32), nullable=False),
        sa.Column("adopted_by_period_end", sa.Boolean(), nullable=False),
        sa.Column("adopted_on", sa.Date(), nullable=True),
        sa.Column("in_eligible_oar", sa.Boolean(), nullable=False),
        sa.Column("in_lists", sa.Boolean(), nullable=False),
        sa.Column("type_oar", sa.Boolean(), nullable=False),
        sa.Column("type_stock_item", sa.Boolean(), nullable=False),
        sa.Column("search_text", sa.String(length=400), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.UniqueConstraint("quarter", "recommendation_row_id", name="uq_i7_quarterly_report_material_row"),
    )
    op.create_index(INDEX, TABLE, ["quarter", "generated_at"], unique=False)


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    op.drop_table(TABLE)
    with op.batch_alter_table(REPORT) as batch:
        batch.drop_column("materials_frozen_at")
