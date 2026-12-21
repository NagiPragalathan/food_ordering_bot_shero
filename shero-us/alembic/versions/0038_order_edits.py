"""orders.edits and orders.top_ups: the admin's order editing (owner, 16 Dec
2026). `edits` is the order's change history (who, when, what changed);
`top_ups` the extra payments asked for when dishes were added to a paid
order. Every existing order starts with both empty.

Done only if missing, so a re-run never fails: a failed migration stops the
app from starting.

Revision ID: 0038_order_edits
Revises: 0037_order_marked_test
Create Date: 2026-12-16
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0038_order_edits"
down_revision = "0037_order_marked_test"
branch_labels = None
depends_on = None

COLUMNS = ("edits", "top_ups")


def _json():
    # As 0030's orders.refunds: JSONB on Postgres; SQLite takes the name as is.
    return postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("orders"):
        return
    have = {c["name"] for c in inspector.get_columns("orders")}
    for name in COLUMNS:
        if name not in have:
            op.add_column("orders", sa.Column(name, _json(), nullable=False,
                                              server_default=sa.text("'[]'")))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("orders"):
        return
    have = {c["name"] for c in inspector.get_columns("orders")}
    with op.batch_alter_table("orders") as batch:
        for name in COLUMNS:
            if name in have:
                batch.drop_column(name)
