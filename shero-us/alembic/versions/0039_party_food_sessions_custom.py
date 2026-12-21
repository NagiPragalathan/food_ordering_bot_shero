"""party_orders: Veg / Non-veg / Both, the event's meal sessions, the cuisines
chosen, and the custom menu the customer describes.

  food_preference  "veg", "nonveg" or "both", chosen on the party page's
                   first step: which dishes the menu lists (and the cart holds)
  meal_sessions    each session of the event: [{"meal": "Lunch", "date":
                   "2026-12-25", "time": "12:30", "guests": 40}, ...];
                   event_date, serving_time and guest_count stay the first
                   (earliest) session's date and time and the most guests,
                   for everything that reads one
  custom_request   the custom menu they asked for: {"items": [{"name",
                   "quantity"}], "note": "..."}
  cuisines         the cuisines they chose before the menu (["South Indian"]):
                   the menu lists only those cuisines' dishes

Every existing order keeps NULL in all three. Done only if missing, so a
re-run never fails: a failed migration stops the app from starting.

Revision ID: 0039_party_food_sessions_custom
Revises: 0038_order_edits
Create Date: 2026-12-17
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0039_party_food_sessions_custom"
down_revision = "0038_order_edits"
branch_labels = None
depends_on = None

COLUMNS = (
    ("food_preference", lambda: sa.String(10)),
    ("meal_sessions", lambda: postgresql.JSONB(astext_type=sa.Text())),
    ("custom_request", lambda: postgresql.JSONB(astext_type=sa.Text())),
    ("cuisines", lambda: postgresql.JSONB(astext_type=sa.Text())),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("party_orders"):
        return
    have = {c["name"] for c in inspector.get_columns("party_orders")}
    for name, kind in COLUMNS:
        if name not in have:
            op.add_column("party_orders", sa.Column(name, kind(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("party_orders"):
        return
    have = {c["name"] for c in inspector.get_columns("party_orders")}
    with op.batch_alter_table("party_orders") as batch:
        for name, _ in COLUMNS:
            if name in have:
                batch.drop_column(name)
