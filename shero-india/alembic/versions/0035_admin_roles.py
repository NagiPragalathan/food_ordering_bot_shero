"""A role for each dashboard login: admin (sees the Party Orders ad spend and
may enter it) or executive (does not). Every existing login is an admin, so
nothing disappears for anyone until a login is made an executive.

Done only if missing, so a re-run never fails: a failed migration stops the
app from starting. The logins live in the default business's database only;
a database without an admin_users table is left alone.

Revision ID: 0035_admin_roles
Revises: 0034_capi_events
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0035_admin_roles"
down_revision = "0034_capi_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("admin_users"):
        return
    if "role" not in {c["name"] for c in inspector.get_columns("admin_users")}:
        op.add_column("admin_users", sa.Column("role", sa.String(20), nullable=False,
                                               server_default="admin"))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("admin_users") and "role" in {
            c["name"] for c in inspector.get_columns("admin_users")}:
        with op.batch_alter_table("admin_users") as batch:
            batch.drop_column("role")
