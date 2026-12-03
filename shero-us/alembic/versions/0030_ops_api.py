"""Ops API additions: refund and cancel reasons, the kitchen's own steps, the
customer's feedback comment, and the signed status webhook's outbox

Revision ID: 0030_ops_api
Revises: 0029_pos_sync
Create Date: 2026-12-03
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0030_ops_api"
down_revision = "0029_pos_sync"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("refund_reason", sa.String(300), nullable=True))
    op.add_column("orders", sa.Column("refunded_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("orders", sa.Column("refunds", postgresql.JSONB(astext_type=sa.Text()),
                                      nullable=False, server_default=sa.text("'[]'")))
    op.add_column("orders", sa.Column("cancel_reason", sa.String(300), nullable=True))
    op.add_column("orders", sa.Column("kitchen_accepted_at", sa.DateTime(timezone=True),
                                      nullable=True))
    op.add_column("orders", sa.Column("preparing_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("orders", sa.Column("feedback_comment", sa.String(1000), nullable=True))

    op.create_table(
        "ops_webhooks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("event", sa.String(40), nullable=False),
        sa.Column("order_number", sa.String(40), nullable=False),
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
    op.create_index("ix_ops_webhooks_order_number", "ops_webhooks", ["order_number"])
    op.create_index("ix_ops_webhooks_queued_at", "ops_webhooks", ["queued_at"])
    op.create_index("ix_ops_webhooks_status", "ops_webhooks", ["status"])
    op.create_index("ix_ops_webhooks_next_attempt_at", "ops_webhooks", ["next_attempt_at"])


def downgrade() -> None:
    op.drop_table("ops_webhooks")
    with op.batch_alter_table("orders") as batch:
        batch.drop_column("feedback_comment")
        batch.drop_column("preparing_at")
        batch.drop_column("kitchen_accepted_at")
        batch.drop_column("cancel_reason")
        batch.drop_column("refunds")
        batch.drop_column("refunded_at")
        batch.drop_column("refund_reason")
