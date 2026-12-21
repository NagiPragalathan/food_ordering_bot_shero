"""Conversion events for Meta (app/services/capi.py), and the ad click id an
SFT lead or a party order came with.

Each step is done only if missing, so a re-run never fails: a failed
migration stops the app from starting.

Revision ID: 0034_capi_events
Revises: 0033_push_subscriptions
Create Date: 2026-12-08
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0034_capi_events"
down_revision = "0033_push_subscriptions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("capi_events"):
        op.create_table(
            "capi_events",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("name", sa.String(40), nullable=False),
            sa.Column("event_id", sa.String(120), nullable=False),
            sa.Column("ctwa_clid", sa.String(500), nullable=False),
            sa.Column("event_time", sa.DateTime(timezone=True), nullable=False),
            sa.Column("value", sa.Numeric(12, 2)),
            sa.Column("currency", sa.String(3)),
            sa.Column("order_id", sa.String(60)),
            sa.Column("content", sa.String(120)),
            sa.Column("sent_at", sa.DateTime(timezone=True)),
            sa.Column("tries", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("gave_up", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("error", sa.String(300)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.UniqueConstraint("event_id", name="uq_capi_events_event_id"),
        )
    op.create_index("ix_capi_events_sent_at", "capi_events", ["sent_at"], if_not_exists=True)
    if inspector.has_table("sft_leads") and "ctwa_clid" not in {
            c["name"] for c in inspector.get_columns("sft_leads")}:
        op.add_column("sft_leads", sa.Column("ctwa_clid", sa.String(500)))
    if inspector.has_table("party_orders") and "ctwa_clid" not in {
            c["name"] for c in inspector.get_columns("party_orders")}:
        op.add_column("party_orders", sa.Column("ctwa_clid", sa.String(500)))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in ("sft_leads", "party_orders"):
        if inspector.has_table(table) and "ctwa_clid" in {
                c["name"] for c in inspector.get_columns(table)}:
            with op.batch_alter_table(table) as batch:
                batch.drop_column("ctwa_clid")
    op.drop_index("ix_capi_events_sent_at", table_name="capi_events", if_exists=True)
    op.drop_table("capi_events", if_exists=True)
