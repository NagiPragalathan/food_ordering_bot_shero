"""orders.payment_method: how the customer paid (UPI QR, UPI app, card...),
saved when the payment is confirmed (owner, 21 Dec 2026). Existing orders
stay empty until the backfill asks the payment service.

Done only if missing, so a re-run never fails: a failed migration stops the
app from starting.

Revision ID: 0040_order_payment_method
Revises: 0039_party_food_sessions_custom
Create Date: 2026-12-21
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0040_order_payment_method"
down_revision = "0039_party_food_sessions_custom"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("orders"):
        return
    if "payment_method" not in {c["name"] for c in inspector.get_columns("orders")}:
        op.add_column("orders", sa.Column("payment_method", sa.String(length=40), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("orders") and "payment_method" in {
            c["name"] for c in inspector.get_columns("orders")}:
        with op.batch_alter_table("orders") as batch:
            batch.drop_column("payment_method")
