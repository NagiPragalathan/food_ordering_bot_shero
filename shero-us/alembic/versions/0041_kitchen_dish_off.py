"""kitchen_dish_off: a dish switched OFF at one kitchen only (Shero USA's
per-kitchen switch, PUT /ops/kitchens/{code}/menu/{sku}, 22 Dec 2026).

Done only if missing, so a re-run never fails: a failed migration stops the
app from starting.

Revision ID: 0041_kitchen_dish_off
Revises: 0040_order_payment_method
Create Date: 2026-12-22
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0041_kitchen_dish_off"
down_revision = "0040_order_payment_method"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("kitchen_dish_off"):
        op.create_table(
            "kitchen_dish_off",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("outlet_id", sa.Uuid(),
                      sa.ForeignKey("outlets.id", ondelete="CASCADE"), nullable=False),
            sa.Column("menu_item_id", sa.Uuid(),
                      sa.ForeignKey("menu_items.id", ondelete="CASCADE"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.UniqueConstraint("outlet_id", "menu_item_id", name="uq_kitchen_dish_off"),
        )
    op.create_index("ix_kitchen_dish_off_outlet_id", "kitchen_dish_off", ["outlet_id"],
                    if_not_exists=True)
    op.create_index("ix_kitchen_dish_off_menu_item_id", "kitchen_dish_off", ["menu_item_id"],
                    if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_kitchen_dish_off_menu_item_id", table_name="kitchen_dish_off",
                  if_exists=True)
    op.drop_index("ix_kitchen_dish_off_outlet_id", table_name="kitchen_dish_off", if_exists=True)
    op.drop_table("kitchen_dish_off", if_exists=True)
