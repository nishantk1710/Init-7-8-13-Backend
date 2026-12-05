"""i7 adoption tracking from SAP's current MARC values: refresh completions, tracking summary, daily history

Revision ID: a7d3e9b14c62
Revises: f4a9c2d71e58
Create Date: 2026-12-02 14:00:00.000000

Additive only -- nothing existing is altered or dropped, so rows written before this keep working.

* ``odata_refresh_completion`` (new): one row per OData set the nightly refresh read and merged successfully, written
  whether or not any row changed. Separate from ``ingestion_run`` on purpose: the I08 register and the I13 snapshot
  rebuild when ``ingestion_run`` gets a row, and this must not make them rebuild every night.
* ``i7_sap_adoption`` (new nullable columns): the tracking summary -- window, best status, first partial / full
  detection, baseline (SAP at generation) and approved targets, and the MARC refresh read.
* ``i7_sap_adoption_check`` (new): the append-only daily history, unique per tracked item and day.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a7d3e9b14c62"
down_revision: Union[str, Sequence[str], None] = "f4a9c2d71e58"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

QUANTITY = sa.Numeric(18, 6)

_SUMMARY_COLUMNS = (
    sa.Column("subject_type", sa.String(length=16), nullable=True),
    sa.Column("request_id", sa.Integer(), nullable=True),
    sa.Column("sap_material_number", sa.String(length=40), nullable=True),
    sa.Column("sap_plant_code", sa.String(length=8), nullable=True),
    sa.Column("window_start", sa.Date(), nullable=True),
    sa.Column("window_end", sa.Date(), nullable=True),
    sa.Column("first_partial_on", sa.Date(), nullable=True),
    sa.Column("last_observed_status", sa.String(length=20), nullable=True),
    sa.Column("finalised_on", sa.Date(), nullable=True),
    sa.Column("outcome_note", sa.String(length=32), nullable=True),
    sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("marc_refresh_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("baseline_rop", QUANTITY, nullable=True),
    sa.Column("baseline_max_stock", QUANTITY, nullable=True),
    sa.Column("baseline_mrp_type", sa.String(length=8), nullable=True),
    sa.Column("approved_rop", QUANTITY, nullable=True),
    sa.Column("approved_max_stock", QUANTITY, nullable=True),
    sa.Column("target_mrp_types", sa.String(length=32), nullable=True),
)


def upgrade() -> None:
    op.create_table(
        "odata_refresh_completion",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("entity_set", sa.String(length=64), nullable=False),
        sa.Column("scope", sa.String(length=64), nullable=False),
        sa.Column("rows", sa.Integer(), nullable=False),
        sa.Column("detail", sa.String(length=255), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_odata_refresh_completion_set", "odata_refresh_completion", ["entity_set", "completed_at"], unique=False
    )

    with op.batch_alter_table("i7_sap_adoption") as batch:
        for column in _SUMMARY_COLUMNS:
            batch.add_column(column.copy())
    op.create_index("ix_i7_sap_adoption_subject_type", "i7_sap_adoption", ["subject_type"], unique=False)

    op.create_table(
        "i7_sap_adoption_check",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tracking_key", sa.String(length=64), nullable=False),
        sa.Column("subject_type", sa.String(length=16), nullable=False),
        sa.Column("sap_material_number", sa.String(length=40), nullable=False),
        sa.Column("sap_plant_code", sa.String(length=8), nullable=False),
        sa.Column("check_date", sa.Date(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("marc_refresh_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("current_rop", QUANTITY, nullable=True),
        sa.Column("current_max_stock", QUANTITY, nullable=True),
        sa.Column("current_mrp_type", sa.String(length=8), nullable=True),
        sa.Column("marc_row_found", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("baseline_rop", QUANTITY, nullable=True),
        sa.Column("baseline_max_stock", QUANTITY, nullable=True),
        sa.Column("baseline_mrp_type", sa.String(length=8), nullable=True),
        sa.Column("approved_rop", QUANTITY, nullable=True),
        sa.Column("approved_max_stock", QUANTITY, nullable=True),
        sa.Column("target_mrp_types", sa.String(length=32), nullable=True),
        sa.Column("observed_status", sa.String(length=20), nullable=False),
        sa.Column("detail", sa.String(length=500), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tracking_key", "check_date", name="uq_i7_sap_adoption_check_day"),
    )
    op.create_index("ix_i7_sap_adoption_check_tracking_key", "i7_sap_adoption_check", ["tracking_key"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_i7_sap_adoption_check_tracking_key", table_name="i7_sap_adoption_check")
    op.drop_table("i7_sap_adoption_check")
    op.drop_index("ix_i7_sap_adoption_subject_type", table_name="i7_sap_adoption")
    with op.batch_alter_table("i7_sap_adoption") as batch:
        for column in reversed(_SUMMARY_COLUMNS):
            batch.drop_column(column.name)
    op.drop_index("ix_odata_refresh_completion_set", table_name="odata_refresh_completion")
    op.drop_table("odata_refresh_completion")
