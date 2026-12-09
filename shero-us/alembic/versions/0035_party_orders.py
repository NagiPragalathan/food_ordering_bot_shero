"""Party Orders for SMO US (app/party/): an event's food, planned on WhatsApp
and the party page.

The same tables as Shero-India's Party Orders (its migrations 0028 to 0030
and 0034's ctwa_clid), made here in one step in their final shape. Each table
is made only if missing, so a re-run never fails: a failed migration stops
Shero US from starting.

Revision ID: 0035_party_orders
Revises: 0034_capi_events
Create Date: 2026-12-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.types import json_server_default

revision = "0035_party_orders"
down_revision = "0034_capi_events"
branch_labels = None
depends_on = None


def _json(name: str, default: str) -> sa.Column:
    return sa.Column(name, postgresql.JSONB(astext_type=sa.Text()), nullable=False,
                     server_default=json_server_default(default, op.get_bind().dialect.name))


def _when(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def _money(name: str) -> sa.Column:
    return sa.Column(name, sa.Numeric(12, 2), nullable=False, server_default="0")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("party_orders"):
        op.create_table(
            "party_orders",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("number", sa.String(24), nullable=False),
            sa.Column("token", sa.String(40), nullable=False),
            sa.Column("whatsapp_number", sa.String(20), nullable=False),
            sa.Column("customer_name", sa.String(120)),
            sa.Column("profile_name", sa.String(120)),
            sa.Column("email", sa.String(255)),
            sa.Column("source", sa.String(60), nullable=False, server_default="WhatsApp"),
            sa.Column("ctwa_clid", sa.String(500)),
            sa.Column("stage", sa.String(40), nullable=False, server_default="PO_NEW_LEAD"),
            sa.Column("step", sa.String(30), nullable=False, server_default="idle"),
            _json("stage_times", "{}"),
            sa.Column("response_tag", sa.String(24)),
            sa.Column("retarget_tag", sa.String(32)),
            _when("closed_at"),
            sa.Column("closed_reason", sa.String(120)),
            sa.Column("event_type", sa.String(60)),
            sa.Column("event_date", sa.Date()),
            sa.Column("guest_count", sa.Integer()),
            sa.Column("serving_time", sa.String(20)),
            sa.Column("postal_code", sa.String(12)),
            sa.Column("address", sa.String(400)),
            sa.Column("latitude", sa.Float()),
            sa.Column("longitude", sa.Float()),
            sa.Column("serviceable", sa.Boolean()),
            sa.Column("outlet_id", sa.Uuid(), sa.ForeignKey("outlets.id", ondelete="SET NULL")),
            sa.Column("outlet_name", sa.String(120)),
            _json("items", "[]"),
            sa.Column("special_instructions", sa.Text()),
            sa.Column("customisation", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("order_type", sa.String(12)),
            _json("bulk_reasons", "[]"),
            _when("submitted_at"),
            _money("dish_total"),
            _money("delivery_fee"),
            _money("tax"),
            _money("discount"),
            sa.Column("promotion_id", sa.Uuid(),
                      sa.ForeignKey("promotions.id", ondelete="SET NULL")),
            sa.Column("promo_code", sa.String(32)),
            sa.Column("promo_title", sa.String(120)),
            _money("total"),
            sa.Column("currency", sa.String(3), nullable=False, server_default="USD"),
            _when("quoted_at"),
            sa.Column("quoted_by", sa.String(120)),
            sa.Column("quote_note", sa.String(600)),
            sa.Column("payment_status", sa.String(20), nullable=False,
                      server_default="not_started"),
            sa.Column("payment_link_id", sa.String(120)),
            sa.Column("checkout_url", sa.Text()),
            _when("payment_link_expires_at"),
            _when("payment_requested_at"),
            sa.Column("payment_id", sa.String(120)),
            _when("paid_at"),
            sa.Column("amount_paid", sa.Numeric(12, 2)),
            sa.Column("test_payment", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("needs_executive", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
            sa.Column("executive_reason", sa.String(300)),
            _when("executive_since"),
            sa.Column("executive_name", sa.String(120)),
            sa.Column("with_team", sa.Boolean(), nullable=False, server_default=sa.false()),
            _when("last_inbound_at"),
            _when("last_outbound_at"),
            _when("last_activity_at"),
            _json("nudges_sent", "{}"),
            _when("nudged_at"),
            _when("followup_at"),
            sa.Column("opted_out", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("fulfilment", sa.String(20)),
            _when("delivered_at"),
            sa.Column("feedback_rating", sa.String(20)),
            sa.Column("feedback_text", sa.String(600)),
            _json("courier", "{}"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
        )
        op.create_index("ix_party_orders_number", "party_orders", ["number"], unique=True)
        op.create_index("ix_party_orders_token", "party_orders", ["token"], unique=True)
        for column in ("whatsapp_number", "stage", "closed_at", "event_date", "payment_status",
                       "payment_link_id", "needs_executive", "last_activity_at", "followup_at",
                       "promotion_id"):
            op.create_index(f"ix_party_orders_{column}", "party_orders", [column])

    if not inspector.has_table("party_events"):
        op.create_table(
            "party_events",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("party_id", sa.Uuid(),
                      sa.ForeignKey("party_orders.id", ondelete="CASCADE"), nullable=False),
            sa.Column("at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("kind", sa.String(24), nullable=False),
            sa.Column("stage", sa.String(40)),
            sa.Column("detail", sa.String(800), nullable=False, server_default=""),
            _json("data", "{}"),
        )
        op.create_index("ix_party_events_party_id", "party_events", ["party_id"])
        op.create_index("ix_party_events_at", "party_events", ["at"])


def downgrade() -> None:
    op.drop_table("party_events", if_exists=True)
    op.drop_table("party_orders", if_exists=True)
