"""orders.marked_test: the team's own test order paid with a real card, left
out of every figure. Every existing order stays unmarked.

Done only if missing, so a re-run never fails: a failed migration stops the
app from starting.

Revision ID: 0037_order_marked_test
Revises: 0036_admin_roles
Create Date: 2026-12-12
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0037_order_marked_test"
down_revision = "0036_admin_roles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("orders"):
        return
    if "marked_test" not in {c["name"] for c in inspector.get_columns("orders")}:
        op.add_column("orders", sa.Column("marked_test", sa.Boolean(), nullable=False,
                                          server_default=sa.false()))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("orders") and "marked_test" in {
            c["name"] for c in inspector.get_columns("orders")}:
        with op.batch_alter_table("orders") as batch:
            batch.drop_column("marked_test")
