"""i7 OAR LightGBM artifacts

Revision ID: a4d7f1c82e35
Revises: f3c9e5a71b24
Create Date: 2026-12-28 10:00:00.000000

A trained LightGBM artifact for sizing OAR materials (docs/i07_oar_sizing_methods.md, C3): its models as text, the held-out metrics and
the gate verdict per demand pattern. Written by the training entry point only; a new training is a new row. Additive: a new table.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a4d7f1c82e35"
down_revision: Union[str, Sequence[str], None] = "f3c9e5a71b24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "i7_oar_lightgbm_model",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("version", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("feature_version", sa.String(length=32), nullable=False),
        sa.Column("feature_names", sa.Text(), nullable=False),
        sa.Column("training_window_start", sa.Date(), nullable=False),
        sa.Column("training_window_end", sa.Date(), nullable=False),
        sa.Column("training_series", sa.Integer(), nullable=False),
        sa.Column("training_rows", sa.Integer(), nullable=False),
        sa.Column("quantile_levels", sa.String(length=200), nullable=False),
        sa.Column("model_count", sa.Integer(), nullable=False),
        sa.Column("seed", sa.Integer(), nullable=False),
        sa.Column("params", sa.Text(), nullable=False),
        sa.Column("policy_id", sa.String(length=64), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("metrics", sa.Text(), nullable=False),
        sa.Column("segments_passed", sa.String(length=200), nullable=False),
        sa.Column("gate_passed", sa.Boolean(), nullable=False),
        sa.Column("models_text", sa.Text(), nullable=False),
        sa.UniqueConstraint("version", name="uq_i7_oar_lightgbm_model_version"),
    )


def downgrade() -> None:
    op.drop_table("i7_oar_lightgbm_model")
