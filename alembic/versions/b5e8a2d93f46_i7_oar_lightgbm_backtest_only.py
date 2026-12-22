"""i7 OAR LightGBM artifacts: backtest-only flag and the month it was trained until

Revision ID: b5e8a2d93f46
Revises: a4d7f1c82e35
Create Date: 2026-12-29 10:00:00.000000

``python -m app.initiatives.i7.oar_lightgbm train --train-until YYYY-MM`` saves an artifact that has only seen months up to that one, so the Phase 7
backtest can replay the following months out of sample. It is flagged ``backtest_only`` and the sizer never loads one. Existing rows are production
artifacts (``backtest_only`` false). Additive: two columns; the downgrade drops them.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b5e8a2d93f46"
down_revision: Union[str, Sequence[str], None] = "a4d7f1c82e35"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("i7_oar_lightgbm_model", sa.Column("backtest_only", sa.Boolean(), nullable=False, server_default=sa.text("0")))
    op.add_column("i7_oar_lightgbm_model", sa.Column("train_until", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("i7_oar_lightgbm_model", "train_until")
    op.drop_column("i7_oar_lightgbm_model", "backtest_only")
