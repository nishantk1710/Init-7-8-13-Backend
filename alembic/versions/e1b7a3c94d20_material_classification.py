"""material classification: the persisted Category / Subcategory per material, and the rebuild runs

Revision ID: e1b7a3c94d20
Revises: d2a6f1c85e37
Create Date: 2026-11-30 10:00:00.000000

New tables only -- nothing existing is altered. ``material_classification`` holds one row per SAP material number
(the classifier is rule-based and deterministic; each row records the classifier version and a hash of the
description it was built from, so a stale row is recognised and never used). ``material_classification_run`` records
each rebuild.

Nothing reads these tables until the OAR category gate is switched on (OAR_CATEGORY_GATE_ENABLED, off by default);
the pipeline's classification stage only fills them.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e1b7a3c94d20"
down_revision: Union[str, Sequence[str], None] = "d2a6f1c85e37"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "material_classification",
        sa.Column("sap_material_number", sa.String(length=40), nullable=False),
        sa.Column("material_type", sa.String(length=8), nullable=True),
        sa.Column("item_class", sa.String(length=24), nullable=False),
        sa.Column("description_hash", sa.String(length=64), nullable=False),
        sa.Column("normalised_description", sa.String(length=500), nullable=True),
        sa.Column("category", sa.String(length=40), nullable=True),
        sa.Column("subcategory", sa.String(length=80), nullable=True),
        sa.Column("axes", sa.String(length=400), nullable=True),
        sa.Column("confidence", sa.String(length=8), nullable=False),
        sa.Column("reason", sa.String(length=48), nullable=False),
        sa.Column("evidence", sa.String(length=1000), nullable=True),
        sa.Column("component_terms", sa.String(length=400), nullable=True),
        sa.Column("tentative_category", sa.String(length=40), nullable=True),
        sa.Column("competing_categories", sa.String(length=200), nullable=True),
        sa.Column("unresolved_words", sa.String(length=300), nullable=True),
        sa.Column("ambiguous", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("multi_component", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("truncated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("classifier_version", sa.String(length=64), nullable=False),
        sa.Column("classified_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("review_status", sa.String(length=16), nullable=False, server_default="UNREVIEWED"),
        sa.PrimaryKeyConstraint("sap_material_number"),
    )
    op.create_index("ix_material_classification_version", "material_classification", ["classifier_version"])
    op.create_index("ix_material_classification_cat_conf", "material_classification", ["category", "confidence"])

    op.create_table(
        "material_classification_run",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("classifier_version", sa.String(length=64), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("materials_seen", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("classified", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("unchanged", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("removed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("high", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("medium", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("low", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("errors", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_material_classification_run_status", "material_classification_run", ["status"])


def downgrade() -> None:
    op.drop_index("ix_material_classification_run_status", table_name="material_classification_run")
    op.drop_table("material_classification_run")
    op.drop_index("ix_material_classification_cat_conf", table_name="material_classification")
    op.drop_index("ix_material_classification_version", table_name="material_classification")
    op.drop_table("material_classification")
