"""A role for each dashboard login: admin (sees ad spend, cost per lead and
per order) or executive (does not). Every existing login is an admin, so
nothing disappears for anyone until a login is made an executive.

Done only if missing, so a re-run never fails: a failed migration stops the
app from starting. The logins live in Shero US's database only; the other
database has no admin_users table and is left alone.

Revision ID: 0036_admin_roles
Revises: 0035_party_orders
Create Date: 2026-12-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0036_admin_roles"
down_revision = "0035_party_orders"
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
