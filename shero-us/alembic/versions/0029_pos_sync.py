"""Shero POS sync (SMO India): the calls we make to the POS, the order's POS
fields, and the dish details a menu push carries

Revision ID: 0029_pos_sync
Revises: 0028_pos_channel
Create Date: 2026-12-02
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0029_pos_sync"
down_revision = "0028_pos_channel"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pos_outbox",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("endpoint", sa.String(20), nullable=False),
        sa.Column("order_number", sa.String(40), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False,
                  server_default=sa.text("'{}'")),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("result", sa.String(300), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("ix_pos_outbox_order_number", "pos_outbox", ["order_number"])
    op.create_index("ix_pos_outbox_queued_at", "pos_outbox", ["queued_at"])
    op.create_index("ix_pos_outbox_status", "pos_outbox", ["status"])
    op.create_index("ix_pos_outbox_next_attempt_at", "pos_outbox", ["next_attempt_at"])

    op.add_column("orders", sa.Column("pos_store_code", sa.String(60), nullable=True))
    op.add_column("orders", sa.Column("pos_order_id", sa.String(40), nullable=True))
    op.add_column("orders", sa.Column("pos_status", sa.String(40), nullable=True))
    op.add_column("orders", sa.Column("pos_status_at", sa.DateTime(timezone=True), nullable=True))

    op.add_column("pos_store_items", sa.Column("description", sa.String(500), nullable=True))
    op.add_column("pos_store_items", sa.Column("image_url", sa.String(500), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pos_store_items") as batch:
        batch.drop_column("image_url")
        batch.drop_column("description")
    with op.batch_alter_table("orders") as batch:
        batch.drop_column("pos_status_at")
        batch.drop_column("pos_status")
        batch.drop_column("pos_order_id")
        batch.drop_column("pos_store_code")
    op.drop_table("pos_outbox")
