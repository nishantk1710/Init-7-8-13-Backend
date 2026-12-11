"""i7 approval chains: keep every save as a new version (append-only)

Revision ID: c4e8a1f26d70
Revises: b3d9f1a47c20
Create Date: 2026-12-11 22:00:00.000000

Every table this platform owns is append-only. The chain table used to be rewritten on each save; it now adds a
``version`` and each save writes a new version, the highest being in force. Existing rows become version 1.
Rebuilt rather than altered in place because the primary key changes and its generated name differs by database.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c4e8a1f26d70"
down_revision: Union[str, Sequence[str], None] = "b3d9f1a47c20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLS = ("chain_key", "position", "role", "updated_by", "updated_at")


def _table(*extra: str) -> sa.TableClause:
    cols = [sa.column(c) for c in (*_COLS[:1], *extra, *_COLS[1:])]
    return sa.table("i7_approval_chain_step", *cols)


def upgrade() -> None:
    old = _table()
    bind = op.get_bind()
    kept = [tuple(r) for r in bind.execute(sa.select(*[old.c[c] for c in _COLS]))]
    op.drop_table("i7_approval_chain_step")
    op.create_table(
        "i7_approval_chain_step",
        sa.Column("chain_key", sa.String(length=16), nullable=False),
        sa.Column("version", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("position", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("role", sa.String(length=64), nullable=False),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("chain_key", "version", "position"),
        sa.UniqueConstraint("chain_key", "version", "role", name="uq_i7_approval_chain_step_version_role"),
    )
    if kept:
        op.bulk_insert(
            _table("version"),
            [dict(zip(("chain_key", "version", *_COLS[1:]), (k, 1, *rest))) for k, *rest in kept],
        )


def downgrade() -> None:
    new = _table("version")
    bind = op.get_bind()
    rows = [tuple(r) for r in bind.execute(sa.select(*[new.c[c] for c in ("chain_key", "version", *_COLS[1:])]))]
    latest: dict[str, int] = {}
    for key, version, *_ in rows:
        latest[key] = max(latest.get(key, 0), version)
    kept = [(k, *rest) for k, v, *rest in rows if v == latest[k]]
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
        op.bulk_insert(_table(), [dict(zip(_COLS, row)) for row in kept])
