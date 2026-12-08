"""i8_assistant_verdict: the shelf as it stood when a line was raised, and the verdict on it

Revision ID: e2d7a4c81b95
Revises: c5b2e7a91f30
Create Date: 2026-12-08 12:00:00.000000

New table only -- nothing existing is altered. One row per 80-series
requisition line raised on or after I8_ASSISTANT_VERDICT_CUTOVER
(``app.initiatives.i8.assistant_verdict``).

Nothing writes to it until I8_ASSISTANT_VERDICT_ENABLED is on (off by
default). The deploy does not run this migration: apply it by hand
(``alembic upgrade head``) before turning the flag on.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e2d7a4c81b95"
down_revision: Union[str, Sequence[str], None] = "c5b2e7a91f30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "i8_assistant_verdict",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        # --- which line ---
        sa.Column("requisition", sa.String(length=10), nullable=False),
        sa.Column("requisition_item", sa.String(length=5), nullable=False),
        sa.Column("material", sa.String(length=18), nullable=False),
        sa.Column("plant", sa.String(length=4), nullable=True),
        sa.Column("line_type", sa.String(length=16), nullable=False),
        sa.Column("raised_on", sa.Date(), nullable=True),
        sa.Column("raised_on_basis", sa.String(length=16), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=18, scale=3), nullable=True),
        sa.Column("session_id", sa.String(length=32), nullable=True),
        # --- the shelf, as at the day ---
        sa.Column(
            "captured_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("capture_kind", sa.String(length=16), nullable=False),
        sa.Column("stock_on_day", sa.Numeric(precision=18, scale=3), nullable=True),
        sa.Column("stock_is_floor", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "stock_condition_unknown", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column(
            "stock_type_move_after", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("reorder_point", sa.Numeric(precision=18, scale=3), nullable=True),
        sa.Column("open_po_on_day", sa.Numeric(precision=18, scale=3), nullable=True),
        sa.Column("open_po_lines", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("open_po_all", sa.Numeric(precision=18, scale=3), nullable=True),
        sa.Column("po_dating_known", sa.Boolean(), nullable=False, server_default=sa.true()),
        # --- the verdict ---
        sa.Column(
            "status", sa.String(length=20), nullable=False, server_default="AWAITING_PRICE"
        ),
        sa.Column("judged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(length=20), nullable=True),
        sa.Column("reason", sa.String(length=400), nullable=True),
        sa.Column("rule_codes", sa.String(length=200), nullable=True),
        sa.Column("findings_json", sa.Text(), nullable=True),
        sa.Column("line_value", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("new_price", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("price_checked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("rule_version", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "requisition", "requisition_item", name="uq_i8_assistant_verdict_key"
        ),
    )
    op.create_index(
        "ix_i8_assistant_verdict_material", "i8_assistant_verdict", ["material", "plant"]
    )
    op.create_index("ix_i8_assistant_verdict_status", "i8_assistant_verdict", ["status"])
    op.create_index("ix_i8_assistant_verdict_raised", "i8_assistant_verdict", ["raised_on"])


def downgrade() -> None:
    op.drop_index("ix_i8_assistant_verdict_raised", table_name="i8_assistant_verdict")
    op.drop_index("ix_i8_assistant_verdict_status", table_name="i8_assistant_verdict")
    op.drop_index("ix_i8_assistant_verdict_material", table_name="i8_assistant_verdict")
    op.drop_table("i8_assistant_verdict")
