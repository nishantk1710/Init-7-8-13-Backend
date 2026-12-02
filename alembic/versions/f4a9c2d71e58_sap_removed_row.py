"""sap_removed_row: raw rows SAP no longer returns -- tracked, confirmed, archived

Revision ID: f4a9c2d71e58
Revises: e1b7a3c94d20
Create Date: 2026-12-02 10:00:00.000000

New table only -- nothing existing is altered. One row per raw_<table> row the
open-documents re-read found missing from SAP (``app.ingest.sap_removed``):
how often and since when it was missed, and, once confirmed and deleted from
raw_<table>, the whole row as it was, so it can be put back.

Nothing writes to it until SAP_REMOVED_ENABLED is on (off by default), and
nothing is deleted from a raw table until SAP_REMOVED_APPLY is on as well.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f4a9c2d71e58"
down_revision: Union[str, Sequence[str], None] = "e1b7a3c94d20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "sap_removed_row",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("entity_set", sa.String(length=64), nullable=False),
        sa.Column("raw_table", sa.String(length=128), nullable=False),
        sa.Column("row_key", sa.String(length=200), nullable=False),
        sa.Column("document_key", sa.String(length=64), nullable=False),
        sa.Column("key_values", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("miss_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("first_missing_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_missing_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("returned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("restored_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("row_json", sa.Text(), nullable=True),
        sa.Column("note", sa.String(length=500), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("raw_table", "row_key", name="uq_sap_removed_row_table_key"),
    )
    op.create_index("ix_sap_removed_row_status", "sap_removed_row", ["raw_table", "status"])


def downgrade() -> None:
    op.drop_index("ix_sap_removed_row_status", table_name="sap_removed_row")
    op.drop_table("sap_removed_row")
