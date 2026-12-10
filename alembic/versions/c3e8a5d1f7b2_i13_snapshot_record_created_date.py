"""i13 snapshot record: a created-date column for the Ledger tabs' date range

Revision ID: c3e8a5d1f7b2
Revises: b7c9e2f4a1d3
Create Date: 2026-12-10 12:00:00.000000

Additive only. ``i13_snapshot_record.d2`` (nullable Date) is when the stored item was created in SAP:
RESB-CRDAT on a reservation (rledger), and on a procurement line (lledger) its PR's EBAN-BADAT, or EKKO-AEDAT for a
PO raised without a PR. Indexed on (version, kind, d2) for the created-from / created-to filter.

Versions stored already keep NULL: ``kinds.RECORD_LAYOUT`` moves to 13 with this, so the next build in the build window
fills it, and until then the routes report that the served version has no created dates.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c3e8a5d1f7b2"
down_revision: Union[str, Sequence[str], None] = "b7c9e2f4a1d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "i13_snapshot_record"
INDEX = "ix_i13_snaprec_d2"


def upgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("d2", sa.Date(), nullable=True))
    op.create_index(INDEX, TABLE, ["version", "kind", "d2"])


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("d2")
