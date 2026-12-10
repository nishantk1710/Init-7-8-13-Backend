"""i7 feature run: record the history window length

Revision ID: b7c9e2f4a1d3
Revises: d8a4f1c63e27
Create Date: 2026-12-10 10:00:00.000000

Additive only. ``i7_feature_run.history_window_months`` (nullable) is the number of complete months
``history_status`` and ``data_sufficiency`` were judged over in the run (``I7_HISTORY_WINDOW_MONTHS``: 24, or 0 for the
explicit all-time setting). Runs that exist already keep NULL: their status is the whole-extract one for an OAR row, and
nothing is rewritten.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7c9e2f4a1d3"
down_revision: Union[str, Sequence[str], None] = "d8a4f1c63e27"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "i7_feature_run"


def upgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("history_window_months", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("history_window_months")
