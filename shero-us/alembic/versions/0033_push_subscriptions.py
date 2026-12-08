"""Browsers that asked for the team's notifications as push: app/services/push.py.

Created only if missing, so a re-run never fails: a failed migration stops
the app from starting.

Revision ID: 0033_push_subscriptions
Revises: 0032_notifications
Create Date: 2026-12-08
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0033_push_subscriptions"
down_revision = "0032_notifications"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("push_subscriptions"):
        op.create_table(
            "push_subscriptions",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("area", sa.String(10), nullable=False),
            sa.Column("endpoint", sa.String(1000), nullable=False),
            sa.Column("p256dh", sa.String(200), nullable=False, server_default=""),
            sa.Column("auth", sa.String(100), nullable=False, server_default=""),
            sa.Column("added_by", sa.String(120), nullable=False, server_default=""),
            sa.Column("urgent_only", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.UniqueConstraint("endpoint", "area", name="uq_push_endpoint_area"),
        )
    op.create_index("ix_push_subscriptions_area", "push_subscriptions", ["area"],
                    if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_push_subscriptions_area", table_name="push_subscriptions", if_exists=True)
    op.drop_table("push_subscriptions", if_exists=True)
