"""i7 recommendation: how the ROP and Max were sized, and the criticality review

Revision ID: d1a5c7e3b902
Revises: c9e4b27a6d51
Create Date: 2026-12-22 10:00:00.000000

Phase 5 of the switchable OAR sizing methods (docs/i07_oar_sizing_methods.md). Additive only; every column is nullable, so
existing rows keep NULL (a row written before this was sized by ``similarity``):

* ``sizing_*`` -- the method requested and the one that answered, the model, the fallback chain, the history tier, the demand
  pattern, the lead-time source, the review flags and the action;
* ``insurance_min_*`` -- the insurance minimum offered to the reviewer of a CRITICALITY_REVIEW row;
* ``criticality_review_*`` -- that reviewer's choice, who made it and when.

Nothing existing is changed or read differently. The downgrade drops them.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d1a5c7e3b902"
down_revision: Union[str, Sequence[str], None] = "c9e4b27a6d51"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "i7_recommendation"

COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("sizing_method_requested", sa.String(length=16)),
    ("sizing_method_used", sa.String(length=16)),
    ("sizing_model_type", sa.String(length=16)),
    ("sizing_model_version", sa.String(length=64)),
    ("sizing_fallback_reason", sa.String(length=200)),
    ("sizing_history_tier", sa.String(length=16)),
    ("sizing_demand_pattern", sa.String(length=16)),
    ("sizing_lead_time_source", sa.String(length=16)),
    ("sizing_review_flags", sa.String(length=200)),
    ("sizing_action", sa.String(length=24)),
    ("insurance_min_rop", sa.Integer()),
    ("insurance_min_max", sa.Integer()),
    ("criticality_review_choice", sa.String(length=24)),
    ("criticality_review_by", sa.String(length=64)),
    ("criticality_review_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    for name, column_type in COLUMNS:
        op.add_column(TABLE, sa.Column(name, column_type, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(COLUMNS):
        op.drop_column(TABLE, name)
