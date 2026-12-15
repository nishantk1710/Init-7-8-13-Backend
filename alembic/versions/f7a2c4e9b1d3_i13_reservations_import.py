"""i13 reservations import: another environment's Reservations tab, served here

Revision ID: f7a2c4e9b1d3
Revises: c4e8a1f26d70
Create Date: 2026-12-15 12:00:00.000000

Two new tables, ``i13_reservations_import_run`` and ``i13_reservations_import``
(see ``app/models/i13_reservations_import.py``), and ``i13_verdict_preview``
(e5b1c7d9a2f4) dropped: the import carries the verdict on every row now. The
downgrade drops the two tables and puts the old one back, empty.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f7a2c4e9b1d3"
down_revision: Union[str, Sequence[str], None] = "c4e8a1f26d70"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RUN = "i13_reservations_import_run"
ROWS = "i13_reservations_import"
OLD = "i13_verdict_preview"


def upgrade() -> None:
    op.create_table(
        RUN,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("exported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("snapshot_version", sa.Integer(), nullable=True),
        sa.Column("sap_as_of", sa.Date(), nullable=True),
        sa.Column("snapshot_built_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ledger_file", sa.String(200), nullable=False),
        sa.Column("sizing_file", sa.String(200), nullable=True),
        sa.Column("sized_from", sa.Date(), nullable=True),
        sa.Column("sized_to", sa.Date(), nullable=True),
        sa.Column("excluded", sa.String(200), nullable=False),
        sa.Column("rows", sa.Integer(), nullable=False),
        sa.Column("loaded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_i13_reservations_import_run_status", RUN, ["status"])
    op.create_table(
        ROWS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey(f"{RUN}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("reservation_number", sa.String(20), nullable=False),
        sa.Column("reservation_item", sa.String(10), nullable=False),
        sa.Column("material", sa.String(40), nullable=False),
        sa.Column("plant", sa.String(10), nullable=False),
        sa.Column("pr_number", sa.String(20), nullable=True),
        sa.Column("lifecycle_status", sa.String(32), nullable=False),
        sa.Column("created_on", sa.Date(), nullable=True),
        sa.Column("is_ai", sa.Boolean(), nullable=False),
        sa.Column("session_id", sa.String(32), nullable=True),
        sa.Column("verdict_class", sa.String(16), nullable=False),
        sa.Column("first_of_item", sa.Boolean(), nullable=False),
        sa.Column("saving_units", sa.Numeric(18, 3), nullable=True),
        sa.Column("saving_value", sa.Numeric(18, 2), nullable=True),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("assessment", sa.Text(), nullable=False),
    )
    op.create_index("ix_i13_reservations_import_run_seq", ROWS, ["run_id", "seq"])
    op.create_index("ix_i13_reservations_import_run_number", ROWS, ["run_id", "reservation_number"])
    op.create_index("ix_i13_reservations_import_run_material", ROWS, ["run_id", "material"])
    op.create_index("ix_i13_reservations_import_run_class", ROWS, ["run_id", "verdict_class"])
    op.create_index("ix_i13_reservations_import_plant", ROWS, ["plant"])
    op.drop_table(OLD)


def downgrade() -> None:
    op.drop_table(ROWS)
    op.drop_table(RUN)
    op.create_table(
        OLD,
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
    op.create_index("ix_i13_verdict_preview_reservation_number", OLD, ["reservation_number"])
    op.create_index("ix_i13_verdict_preview_material", OLD, ["material"])
    op.create_index("ix_i13_verdict_preview_plant", OLD, ["plant"])
    op.create_index("ix_i13_verdict_preview_outcome", OLD, ["outcome"])
    op.create_index("ix_i13_verdict_preview_verdict", OLD, ["verdict"])
