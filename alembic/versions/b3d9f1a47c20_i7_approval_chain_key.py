"""i7 approval chains: add chain_key so one table holds the OAR and stock-item chains

Revision ID: b3d9f1a47c20
Revises: a1c4e7d92b36
Create Date: 2026-12-11 20:00:00.000000

The table from a1c4e7d92b36 held one (OAR) chain keyed by position alone. It now holds two, keyed by
(chain_key, position). Any rows already saved are kept as the 'oar' chain. Rebuilt rather than altered in place,
because the primary key changes and its generated name differs between databases.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b3d9f1a47c20"
down_revision: Union[str, Sequence[str], None] = "a1c4e7d92b36"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD = sa.table(
    "i7_approval_chain_step",
    sa.column("position", sa.Integer),
    sa.column("role", sa.String),
    sa.column("updated_by", sa.String),
    sa.column("updated_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    bind = op.get_bind()
    kept = [tuple(row) for row in bind.execute(sa.select(_OLD.c.position, _OLD.c.role, _OLD.c.updated_by, _OLD.c.updated_at))]
    op.drop_table("i7_approval_chain_step")
    op.create_table(
        "i7_approval_chain_step",
        sa.Column("chain_key", sa.String(length=16), nullable=False),
        sa.Column("position", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("role", sa.String(length=64), nullable=False),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("chain_key", "position"),
        sa.UniqueConstraint("chain_key", "role", name="uq_i7_approval_chain_step_key_role"),
    )
    if kept:
        new = sa.table(
            "i7_approval_chain_step",
            sa.column("chain_key", sa.String),
            sa.column("position", sa.Integer),
            sa.column("role", sa.String),
            sa.column("updated_by", sa.String),
            sa.column("updated_at", sa.DateTime(timezone=True)),
        )
        op.bulk_insert(
            new,
            [{"chain_key": "oar", "position": p, "role": r, "updated_by": by, "updated_at": at} for p, r, by, at in kept],
        )


def downgrade() -> None:
    bind = op.get_bind()
    new = sa.table(
        "i7_approval_chain_step",
        sa.column("chain_key", sa.String),
        sa.column("position", sa.Integer),
        sa.column("role", sa.String),
        sa.column("updated_by", sa.String),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    kept = [
        tuple(row)
        for row in bind.execute(
            sa.select(new.c.position, new.c.role, new.c.updated_by, new.c.updated_at).where(new.c.chain_key == "oar")
        )
    ]
    op.drop_table("i7_approval_chain_step")
    op.create_table(
        "i7_approval_chain_step",
        sa.Column("position", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("role", sa.String(length=64), nullable=False),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("position"),
        sa.UniqueConstraint("role", name="uq_i7_approval_chain_step_role"),
    )
    if kept:
        op.bulk_insert(_OLD, [{"position": p, "role": r, "updated_by": by, "updated_at": at} for p, r, by, at in kept])
