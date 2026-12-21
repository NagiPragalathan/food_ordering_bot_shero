"""The team's notifications (the dashboard's bell): app/services/notify.py.

Created only if missing, so a re-run never fails: a failed migration stops
the app from starting.

Revision ID: 0032_notifications
Revises: 0031_report_indexes
Create Date: 2026-12-08
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0032_notifications"
down_revision = "0031_report_indexes"
branch_labels = None
depends_on = None

INDEXES = (("ix_notifications_area_read", ["area", "read_at"]),
           ("ix_notifications_area_last", ["area", "last_at"]),
           ("ix_notifications_ref", ["ref"]))


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("notifications"):
        op.create_table(
            "notifications",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("area", sa.String(10), nullable=False),
            sa.Column("kind", sa.String(12), nullable=False),
            sa.Column("level", sa.String(8), nullable=False, server_default="info"),
            sa.Column("event", sa.String(60), nullable=False),
            sa.Column("ref", sa.String(160), nullable=False),
            sa.Column("title", sa.String(160), nullable=False),
            sa.Column("detail", sa.String(600), nullable=False, server_default=""),
            sa.Column("link", sa.String(300)),
            sa.Column("count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("last_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("read_at", sa.DateTime(timezone=True)),
            sa.Column("read_by", sa.String(120)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
        )
    for name, columns in INDEXES:
        op.create_index(name, "notifications", columns, if_not_exists=True)


def downgrade() -> None:
    for name, _columns in reversed(INDEXES):
        op.drop_index(name, table_name="notifications", if_exists=True)
    op.drop_table("notifications", if_exists=True)
