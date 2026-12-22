"""A dish switched OFF at one kitchen only (services/kitchen_dishes.py).

Shero USA's per-kitchen switch, PUT /ops/kitchens/{code}/menu/{sku}
(22 Dec 2026). No row: the kitchen follows the dish's own switch (MenuItem.
is_available, PUT /ops/menu/{sku}). A kitchen-level ON removes the row; it
never overrides a global OFF.
"""

from __future__ import annotations

import uuid

from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class KitchenDishOff(Base, UUIDPrimaryKey, Timestamps):
    __tablename__ = "kitchen_dish_off"
    __table_args__ = (UniqueConstraint("outlet_id", "menu_item_id", name="uq_kitchen_dish_off"),)

    outlet_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("outlets.id", ondelete="CASCADE"), nullable=False, index=True)
    menu_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("menu_items.id", ondelete="CASCADE"), nullable=False, index=True)
