"""i8 register import: another environment's Repair Register, served here

Revision ID: a7d2f1b64c09
Revises: ("f7a2c4e9b1d3", "a7c3e91d5b24")
Create Date: 2026-12-15 16:00:00.000000

Two new tables, ``i8_register_import_run`` and ``i8_register_import_verdict``
(see ``app/models/i8_register_import.py``). Nothing existing is touched: the
register goes on serving this environment's own ``i8_snapshot_run`` for every
request that does not ask for an import. The downgrade drops both.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a7d2f1b64c09"
# Also a MERGE. f7a2c4e9b1d3 (I13 reservations import) and a7c3e91d5b24 (I7
# quarterly frozen materials) were both branched from c4e8a1f26d70 and landed
# on dev within minutes of each other, leaving two heads -- which
# ``alembic upgrade head`` refuses, and non-prod migrates on startup. Naming
# both here puts the tree back on one head; it adds no ordering between them,
# because there is none to add.
down_revision: Union[str, Sequence[str], None] = ("f7a2c4e9b1d3", "a7c3e91d5b24")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RUN = "i8_register_import_run"
VERDICT = "i8_register_import_verdict"


def upgrade() -> None:
    op.create_table(
        RUN,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("exported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reference_date", sa.Date(), nullable=True),
        sa.Column("snapshot_built_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("snapshot_version", sa.Integer(), nullable=True),
        sa.Column("codec_version", sa.Integer(), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=True),
        sa.Column("payload_bytes", sa.Integer(), nullable=True),
        sa.Column("lines", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("verdicts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source_file", sa.String(length=260), nullable=True),
        sa.Column("loaded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f(f"ix_{RUN}_status"), RUN, ["status"])
    op.create_index(op.f(f"ix_{RUN}_source"), RUN, ["source"])

    op.create_table(
        VERDICT,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("requisition", sa.String(length=10), nullable=False),
        sa.Column("requisition_item", sa.String(length=5), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], [f"{RUN}.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f(f"ix_{VERDICT}_run_id"), VERDICT, ["run_id"])
    op.create_index(
        "ix_i8_register_import_verdict_key", VERDICT, ["run_id", "requisition", "requisition_item"]
    )


def downgrade() -> None:
    op.drop_index("ix_i8_register_import_verdict_key", table_name=VERDICT)
    op.drop_index(op.f(f"ix_{VERDICT}_run_id"), table_name=VERDICT)
    op.drop_table(VERDICT)
    op.drop_index(op.f(f"ix_{RUN}_source"), table_name=RUN)
    op.drop_index(op.f(f"ix_{RUN}_status"), table_name=RUN)
    op.drop_table(RUN)
