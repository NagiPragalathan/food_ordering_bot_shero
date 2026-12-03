"""Party Orders: the Shiprocket rider booked for a paid order

Revision ID: 0030_party_courier
Revises: 0029_party_order_pin
Create Date: 2026-12-03
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0030_party_courier"
down_revision = "0029_party_order_pin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("party_orders", sa.Column(
        "courier", postgresql.JSONB(astext_type=sa.Text()), nullable=False,
        server_default=sa.text("'{}'")))


def downgrade() -> None:
    with op.batch_alter_table("party_orders") as table:
        table.drop_column("courier")
