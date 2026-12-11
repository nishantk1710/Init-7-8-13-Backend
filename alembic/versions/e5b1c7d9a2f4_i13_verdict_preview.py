"""i13 verdict preview: the OAR Verdict worked out on prod, for non-prod's Reservations tab

Revision ID: e5b1c7d9a2f4
Revises: c3e8a5d1f7b2
Create Date: 2026-12-11 12:00:00.000000

Additive and temporary. One new table, ``i13_verdict_preview``, one row of results per
reservation item (see ``app/models/i13_verdict_preview.py``). Nothing existing changes;
the downgrade drops the table.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e5b1c7d9a2f4"
down_revision: Union[str, Sequence[str], None] = "c3e8a5d1f7b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "i13_verdict_preview"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("reservation_number", sa.String(20), nullable=False),
        sa.Column("reservation_item", sa.String(10), nullable=False),
        sa.Column("material", sa.String(40), nullable=False),
        sa.Column("plant", sa.String(10), nullable=False),
        sa.Column("raised_on", sa.Date(), nullable=True),
        sa.Column("required_by", sa.Date(), nullable=True),
        sa.Column("window_months", sa.Integer(), nullable=True),
        sa.Column("reserved", sa.Numeric(18, 3), nullable=False),
        sa.Column("unit", sa.String(8), nullable=True),
        sa.Column("issued", sa.Numeric(18, 3), nullable=False),
        sa.Column("pattern", sa.String(24), nullable=True),
        sa.Column("stock_on_day", sa.Numeric(18, 3), nullable=True),
        sa.Column("open_po_on_day", sa.Numeric(18, 3), nullable=True),
        sa.Column("claimed_same_day", sa.Numeric(18, 3), nullable=True),
        sa.Column("available", sa.Numeric(18, 3), nullable=True),
        sa.Column("bought_new", sa.Numeric(18, 3), nullable=True),
        sa.Column("suggested", sa.Numeric(18, 3), nullable=True),
        sa.Column("outcome", sa.String(24), nullable=False),
        sa.Column("verdict", sa.String(24), nullable=False),
        sa.Column("saving_qty", sa.Numeric(18, 3), nullable=False),
        sa.Column("unit_price", sa.Numeric(18, 4), nullable=True),
        sa.Column("saving_value", sa.Numeric(18, 2), nullable=True),
        sa.Column("saving_reason", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("source_file", sa.String(200), nullable=False),
        sa.Column("loaded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("reservation_number", "reservation_item", name="uq_i13_verdict_preview_item"),
    )
    op.create_index("ix_i13_verdict_preview_reservation_number", TABLE, ["reservation_number"])
    op.create_index("ix_i13_verdict_preview_material", TABLE, ["material"])
    op.create_index("ix_i13_verdict_preview_plant", TABLE, ["plant"])
    op.create_index("ix_i13_verdict_preview_outcome", TABLE, ["outcome"])
    op.create_index("ix_i13_verdict_preview_verdict", TABLE, ["verdict"])


def downgrade() -> None:
    op.drop_table(TABLE)
