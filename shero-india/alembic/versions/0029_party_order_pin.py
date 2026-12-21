"""Party Orders: where the customer put the pin on the map

Revision ID: 0029_party_order_pin
Revises: 0028_party_orders
Create Date: 2026-11-30
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0029_party_order_pin"
down_revision = "0028_party_orders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("party_orders", sa.Column("latitude", sa.Float(), nullable=True))
    op.add_column("party_orders", sa.Column("longitude", sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("party_orders") as table:
        table.drop_column("longitude")
        table.drop_column("latitude")
