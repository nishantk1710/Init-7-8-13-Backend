"""i7 quarterly report: keep the final report's Stock item to OAR rows with it

Revision ID: a7c3e91d5b24
Revises: c4e8a1f26d70
Create Date: 2026-12-14 18:00:00.000000

Additive only.

* ``i7_quarterly_report.reverse_frozen_at`` (nullable): when the final report's Stock item to OAR rows were saved with it.
  Existing reports keep NULL, and their Stock item to OAR sheets are read from the stored runs as before.
* ``i7_quarterly_report_reverse_material``: the Min-Max -> OAR rows of the final report, so the Stock item to OAR sheets
  do not empty out when the pipeline prunes the run's own rows.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a7c3e91d5b24"
down_revision: Union[str, Sequence[str], None] = "c4e8a1f26d70"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

REPORT = "i7_quarterly_report"
TABLE = "i7_quarterly_report_reverse_material"
INDEX = "ix_i7_quarterly_report_reverse_quarter"


def upgrade() -> None:
    with op.batch_alter_table(REPORT) as batch:
        batch.add_column(sa.Column("reverse_frozen_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("quarter", sa.String(length=16), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("sap_material_number", sa.String(length=40), nullable=False),
        sa.Column("sap_plant_code", sa.String(length=8), nullable=False),
        sa.Column("convert_to_oar", sa.Boolean(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.UniqueConstraint("quarter", "sap_material_number", "sap_plant_code", name="uq_i7_quarterly_report_reverse_row"),
    )
    op.create_index(INDEX, TABLE, ["quarter", "sort_order"], unique=False)


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    op.drop_table(TABLE)
    with op.batch_alter_table(REPORT) as batch:
        batch.drop_column("reverse_frozen_at")
