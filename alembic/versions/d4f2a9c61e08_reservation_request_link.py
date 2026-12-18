"""reservation_request_link: SAP reservation request items tied to request lines, with their HOD chain

Revision ID: d4f2a9c61e08
Revises: c3e8a5d1f7b2
Create Date: 2026-12-11 12:00:00.000000

Additive only: one new table, filled by ``app.assistant.rr_approval.sync`` from the
ZMM_RESREQ / ZMM_RESREQ_ITM views. Nothing reads it until the sync has run, and the
request API leaves the approval block out while the table is missing, so deploying
the code before this migration is harmless.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4f2a9c61e08"
down_revision: Union[str, Sequence[str], None] = "c3e8a5d1f7b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "reservation_request_link"


def upgrade() -> None:
    levels = []
    for n in range(1, 5):
        levels += [
            sa.Column(f"level{n}_status", sa.String(length=1), nullable=True),
            sa.Column(f"level{n}_by", sa.String(length=16), nullable=True),
            sa.Column(f"level{n}_on", sa.Date(), nullable=True),
        ]
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("request_id", sa.String(length=32), nullable=False),
        sa.Column("session_id", sa.String(length=32), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=True),
        sa.Column("rr_number", sa.String(length=20), nullable=False),
        sa.Column("rr_item", sa.String(length=10), nullable=False),
        sa.Column("material", sa.String(length=40), nullable=False),
        sa.Column("plant", sa.String(length=10), nullable=False),
        sa.Column("department_code", sa.String(length=16), nullable=True),
        sa.Column("item_value", sa.Numeric(precision=18, scale=3), nullable=True),
        sa.Column("rr_created_on", sa.Date(), nullable=True),
        sa.Column("rr_created_by", sa.String(length=16), nullable=True),
        *levels,
        sa.Column("deleted", sa.Boolean(), nullable=False),
        sa.Column("reservation_number", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("current_level", sa.Integer(), nullable=True),
        sa.Column("levels_needed", sa.Integer(), nullable=False),
        sa.Column("pending_since", sa.Date(), nullable=True),
        sa.Column("is_current", sa.Boolean(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("status_changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("rr_number", "rr_item", name="uq_reservation_request_link_item"),
    )
    op.create_index(op.f("ix_reservation_request_link_session_id"), TABLE, ["session_id"])
    op.create_index(op.f("ix_reservation_request_link_rr_number"), TABLE, ["rr_number"])
    op.create_index("ix_reservation_request_link_request_current", TABLE, ["request_id", "is_current", "status"])


def downgrade() -> None:
    op.drop_index("ix_reservation_request_link_request_current", table_name=TABLE)
    op.drop_index(op.f("ix_reservation_request_link_rr_number"), table_name=TABLE)
    op.drop_index(op.f("ix_reservation_request_link_session_id"), table_name=TABLE)
    op.drop_table(TABLE)
