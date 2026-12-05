"""i7 manual pipeline run: who asked, why, and the attempts of one request

Revision ID: c5b2e7a91f30
Revises: a7d3e9b14c62
Create Date: 2026-12-03 10:00:00.000000

Additive only: five nullable columns on ``i7_pipeline_run``. Quarterly and script-started runs leave them empty, and
every existing row stays valid.

* ``requested_by`` / ``request_reason``: the Inventory Controller who pressed "Generate new recommendations", and why.
* ``attempt`` / ``retry_of_run_id``: 1 for the request, 2.. for its automatic retries, which point at the first attempt.
* ``next_retry_at``: on a failed attempt, when its retry is due.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c5b2e7a91f30"
down_revision: Union[str, Sequence[str], None] = "a7d3e9b14c62"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "i7_pipeline_run"
INDEX = "ix_i7_pipeline_run_retry_of_run_id"


def upgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("requested_by", sa.String(length=128), nullable=True))
        batch.add_column(sa.Column("request_reason", sa.String(length=500), nullable=True))
        batch.add_column(sa.Column("attempt", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("retry_of_run_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(INDEX, TABLE, ["retry_of_run_id"], unique=False)


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("next_retry_at")
        batch.drop_column("retry_of_run_id")
        batch.drop_column("attempt")
        batch.drop_column("request_reason")
        batch.drop_column("requested_by")
