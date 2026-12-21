"""i7: criticality review decisions, the values source, and the downgrade outcome

Revision ID: e2b8d4f60a13
Revises: d1a5c7e3b902
Create Date: 2026-12-23 10:00:00.000000

Phase 6 of the switchable OAR sizing methods (docs/i07_oar_sizing_methods.md):

* ``i7_criticality_review_decision`` -- a reviewer's answer to a criticality review, per material-plant, so a later run does not
  raise the same review again; superseded when the material's criticality or history tier changes. The active ``NORMAL`` decisions
  are the pending criticality changes the inventory team makes in SAP.
* ``i7_recommendation.values_source`` -- ``SIZED`` or ``INSURANCE_MINIMUM``. Nullable: existing rows keep NULL.

The new status ``DOWNGRADE_RECOMMENDED`` needs no change here (``status`` is a 32-character string). Additive only; the
downgrade drops both.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e2b8d4f60a13"
down_revision: Union[str, Sequence[str], None] = "d1a5c7e3b902"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "i7_criticality_review_decision"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("sap_material_number", sa.String(length=40), nullable=False),
        sa.Column("sap_plant_code", sa.String(length=8), nullable=False),
        sa.Column("recommendation_id", sa.String(length=64), nullable=False),
        sa.Column("choice", sa.String(length=24), nullable=False),
        sa.Column("decided_by", sa.String(length=64), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("comment", sa.String(length=1000), nullable=True),
        sa.Column("criticality", sa.String(length=16), nullable=True),
        sa.Column("history_tier", sa.String(length=16), nullable=True),
        sa.Column("insurance_min_rop", sa.Integer(), nullable=True),
        sa.Column("insurance_min_max", sa.Integer(), nullable=True),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("superseded_reason", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_i7_criticality_review_decision_key", TABLE, ["sap_material_number", "sap_plant_code", "superseded_at"]
    )
    op.add_column("i7_recommendation", sa.Column("values_source", sa.String(length=24), nullable=True))


def downgrade() -> None:
    op.drop_column("i7_recommendation", "values_source")
    op.drop_index("ix_i7_criticality_review_decision_key", table_name=TABLE)
    op.drop_table(TABLE)
