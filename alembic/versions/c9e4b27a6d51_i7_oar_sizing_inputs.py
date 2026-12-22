"""i7 OAR sizing inputs: issue lines, MARA creation date, own-usage features

Revision ID: c9e4b27a6d51
Revises: a7d2f1b64c09
Create Date: 2026-12-21 10:00:00.000000

Phase 1 of the switchable OAR sizing methods (docs/i07_oar_sizing_methods.md). Additive only:

* ``i7_staged_issue_line`` -- one row per single issue of an OAR-scope material-plant (reversals netted), so issue-size
  percentiles can be computed. Rebuilt on every staging run.
* ``i7_staged_material.created_on`` -- MARA.ERSDA, the start of a young material's own-usage window.
* ``i7_staging_run.issue_lines_staged`` -- the new staging step's saved count (0 on every existing run).
* ``i7_material_feature.oar_*`` -- the own-usage inputs for OAR material-plants. Nullable: existing rows keep NULL
  until the next feature build.

Nothing existing is changed or read differently. The downgrade drops all of it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c9e4b27a6d51"
down_revision: Union[str, Sequence[str], None] = "a7d2f1b64c09"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

QUANTITY = sa.Numeric(18, 3)
STATISTIC = sa.Numeric(18, 6)

FEATURE_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("oar_history_tier", sa.String(length=16)),
    ("oar_age_source", sa.String(length=16)),
    ("oar_window_start", sa.Date()),
    ("oar_window_months", sa.Integer()),
    ("oar_demand_months", sa.Integer()),
    ("oar_issue_events", sa.Integer()),
    ("oar_total_qty", QUANTITY),
    ("oar_mean_monthly_qty", STATISTIC),
    ("oar_std_monthly_qty", STATISTIC),
    ("oar_mean_nonzero_qty", STATISTIC),
    ("oar_std_nonzero_qty", STATISTIC),
    ("oar_adi", STATISTIC),
    ("oar_cv_squared", STATISTIC),
    ("oar_demand_pattern", sa.String(length=32)),
    ("oar_mean_issue_size", STATISTIC),
    ("oar_p75_issue_size", STATISTIC),
    ("oar_max_issue_size", STATISTIC),
    ("oar_issue_size_source", sa.String(length=24)),
    ("oar_lead_time_days", STATISTIC),
    ("oar_lead_time_source", sa.String(length=24)),
    ("oar_sigma_lead_time_days", STATISTIC),
)


def upgrade() -> None:
    op.create_table(
        "i7_staged_issue_line",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("sap_material_number", sa.String(length=40), nullable=False),
        sa.Column("sap_plant_code", sa.String(length=8), nullable=False),
        sa.Column("posting_date", sa.Date(), nullable=False),
        sa.Column("net_quantity", QUANTITY, nullable=False),
        sa.Column("staging_run_id", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_i7_staged_issue_line_series",
        "i7_staged_issue_line",
        ["sap_material_number", "sap_plant_code", "posting_date"],
    )
    op.create_index("ix_i7_staged_issue_line_staging_run_id", "i7_staged_issue_line", ["staging_run_id"])

    op.add_column("i7_staged_material", sa.Column("created_on", sa.Date(), nullable=True))
    op.add_column(
        "i7_staging_run",
        sa.Column("issue_lines_staged", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    for name, column_type in FEATURE_COLUMNS:
        op.add_column("i7_material_feature", sa.Column(name, column_type, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(FEATURE_COLUMNS):
        op.drop_column("i7_material_feature", name)
    if op.get_bind().dialect.name == "mssql":
        # SQL Server will not drop a column that still has its (system-named) DEFAULT constraint.
        op.execute(
            """
            DECLARE @constraint sysname;
            SELECT @constraint = dc.name
              FROM sys.default_constraints dc
              JOIN sys.columns c ON c.object_id = dc.parent_object_id AND c.column_id = dc.parent_column_id
             WHERE dc.parent_object_id = OBJECT_ID('i7_staging_run') AND c.name = 'issue_lines_staged';
            IF @constraint IS NOT NULL EXEC('ALTER TABLE i7_staging_run DROP CONSTRAINT ' + @constraint);
            """
        )
    op.drop_column("i7_staging_run", "issue_lines_staged")
    op.drop_column("i7_staged_material", "created_on")
    op.drop_index("ix_i7_staged_issue_line_staging_run_id", table_name="i7_staged_issue_line")
    op.drop_index("ix_i7_staged_issue_line_series", table_name="i7_staged_issue_line")
    op.drop_table("i7_staged_issue_line")
