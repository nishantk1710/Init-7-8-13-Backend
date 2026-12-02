"""i13_non_ai_suggestion: what the assistant would have suggested on the day for Non-AI OAR reservations

Revision ID: b7c3e9a15d42
Revises: f4a9c2d71e58
Create Date: 2026-12-02 16:00:00.000000

New table only -- nothing existing is altered. One row per Non-AI OAR
reservation item (a NO_PLAN exception), sized by the demand-pattern rule as of
the day it was raised (``app.initiatives.i13.non_ai_suggestion``).

Nothing writes to it until I13_NON_AI_SUGGESTION_ENABLED is on (off by
default). The deploy does not run this migration: apply it by hand
(``alembic upgrade head``) before turning the flag on.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7c3e9a15d42"
down_revision: Union[str, Sequence[str], None] = "f4a9c2d71e58"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "i13_non_ai_suggestion",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("reservation_number", sa.String(length=20), nullable=False),
        sa.Column("reservation_item", sa.String(length=10), nullable=False),
        sa.Column("material", sa.String(length=40), nullable=False),
        sa.Column("plant", sa.String(length=10), nullable=False),
        sa.Column("created_on", sa.Date(), nullable=False),
        sa.Column("created_on_basis", sa.String(length=8), nullable=False),
        sa.Column("requirement_date", sa.Date(), nullable=True),
        sa.Column("reserved_quantity", sa.Numeric(18, 3), nullable=False),
        sa.Column("unit", sa.String(length=10), nullable=True),
        sa.Column("history_last_month", sa.String(length=7), nullable=False),
        sa.Column("series_json", sa.Text(), nullable=False),
        sa.Column("average", sa.Float(), nullable=False),
        sa.Column("issue_months", sa.Integer(), nullable=False),
        sa.Column("pattern", sa.String(length=16), nullable=False),
        sa.Column("adi", sa.Float(), nullable=True),
        sa.Column("cv2", sa.Float(), nullable=True),
        sa.Column("window_months", sa.Integer(), nullable=True),
        sa.Column("window_basis", sa.String(length=8), nullable=False),
        sa.Column("service_level", sa.Float(), nullable=False),
        sa.Column("z", sa.Float(), nullable=True),
        sa.Column("spread", sa.Float(), nullable=True),
        sa.Column("buffer", sa.Float(), nullable=True),
        sa.Column("chance", sa.Float(), nullable=True),
        sa.Column("plan_months", sa.Integer(), nullable=True),
        sa.Column("typical_size", sa.Float(), nullable=True),
        sa.Column("largest_month", sa.Float(), nullable=True),
        sa.Column("raw", sa.Float(), nullable=True),
        sa.Column("plan", sa.Integer(), nullable=True),
        sa.Column("ceiling", sa.Integer(), nullable=True),
        sa.Column("capped", sa.Boolean(), nullable=False),
        sa.Column("target", sa.Float(), nullable=True),
        sa.Column("stock_on_day", sa.Numeric(18, 3), nullable=True),
        sa.Column("open_po_on_day", sa.Numeric(18, 3), nullable=False),
        sa.Column("held", sa.Float(), nullable=False),
        sa.Column("stock_rebuilt_negative", sa.Boolean(), nullable=False),
        sa.Column("stock_type_moves_after", sa.Boolean(), nullable=False),
        sa.Column("workings_json", sa.Text(), nullable=False),
        sa.Column("suggested", sa.Integer(), nullable=True),
        sa.Column("advisory", sa.Boolean(), nullable=False),
        sa.Column("counts_saving", sa.Boolean(), nullable=False),
        sa.Column("difference", sa.Numeric(18, 3), nullable=True),
        sa.Column("saving_quantity", sa.Numeric(18, 3), nullable=True),
        sa.Column("unit_price", sa.Numeric(18, 4), nullable=True),
        sa.Column("price_note", sa.String(length=200), nullable=True),
        sa.Column("saving_value", sa.Numeric(18, 2), nullable=True),
        sa.Column("currency", sa.String(length=5), nullable=True),
        sa.Column("outcome", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("capture_kind", sa.String(length=12), nullable=False),
        sa.Column("rule_version", sa.String(length=40), nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("reservation_number", "reservation_item", name="uq_i13_non_ai_suggestion_key"),
    )
    op.create_index("ix_i13_non_ai_suggestion_material", "i13_non_ai_suggestion", ["material", "plant"])
    op.create_index("ix_i13_non_ai_suggestion_created", "i13_non_ai_suggestion", ["created_on"])


def downgrade() -> None:
    op.drop_index("ix_i13_non_ai_suggestion_created", table_name="i13_non_ai_suggestion")
    op.drop_index("ix_i13_non_ai_suggestion_material", table_name="i13_non_ai_suggestion")
    op.drop_table("i13_non_ai_suggestion")
