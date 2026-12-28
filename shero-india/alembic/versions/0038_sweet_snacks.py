"""Sweet & Snacks: snack box subscriptions and one-time orders (app/snacks/)

Revision ID: 0038_sweet_snacks
Revises: 0037_party_food_sessions_custom
Create Date: 2026-12-18
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.types import json_server_default

revision = "0038_sweet_snacks"
down_revision = "0037_party_food_sessions_custom"
branch_labels = None
depends_on = None


def _json(name: str, default: str) -> sa.Column:
    return sa.Column(name, postgresql.JSONB(astext_type=sa.Text()), nullable=False,
                     server_default=json_server_default(default, op.get_bind().dialect.name))


def _when(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def _money(name: str) -> sa.Column:
    return sa.Column(name, sa.Numeric(12, 2), nullable=False, server_default="0")


def _stamps() -> list[sa.Column]:
    return [sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now())]


def _false(name: str) -> sa.Column:
    return sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false())


def upgrade() -> None:
    op.create_table(
        "snack_subscriptions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("seq", sa.Integer(), nullable=False, unique=True),
        sa.Column("number", sa.String(24), nullable=False),
        sa.Column("token", sa.String(40), nullable=False),
        sa.Column("whatsapp_number", sa.String(20), nullable=False),
        sa.Column("customer_name", sa.String(120)),
        sa.Column("profile_name", sa.String(120)),
        sa.Column("email", sa.String(255)),
        sa.Column("source", sa.String(60), nullable=False, server_default="WhatsApp"),
        sa.Column("entry_source", sa.String(30)),
        sa.Column("ctwa_clid", sa.String(500)),
        sa.Column("kind", sa.String(12)),
        sa.Column("stage", sa.String(30), nullable=False, server_default="SNS_START"),
        sa.Column("step", sa.String(30), nullable=False, server_default="idle"),
        _json("stage_times", "{}"),
        sa.Column("status", sa.String(16), nullable=False, server_default="lead"),
        sa.Column("plan", sa.String(16)),
        sa.Column("deliveries_per_cycle", sa.Integer()),
        sa.Column("box_mode", sa.String(12)),
        sa.Column("billing", sa.String(8), nullable=False, server_default="link"),
        _json("items", "[]"),
        _json("interests", "{}"),
        sa.Column("notes", sa.Text()),
        sa.Column("postal_code", sa.String(12)),
        sa.Column("city", sa.String(80)),
        sa.Column("state", sa.String(80)),
        sa.Column("address", sa.String(400)),
        sa.Column("latitude", sa.Float()),
        sa.Column("longitude", sa.Float()),
        sa.Column("serviceable", sa.Boolean()),
        sa.Column("outlet_id", sa.Uuid(), sa.ForeignKey("outlets.id", ondelete="SET NULL")),
        sa.Column("outlet_name", sa.String(120)),
        _json("weeks", "[]"),
        sa.Column("weekday", sa.Integer()),
        sa.Column("time_slot", sa.String(40)),
        sa.Column("deliver_on", sa.Date()),
        sa.Column("first_delivery_on", sa.Date()),
        sa.Column("next_delivery_on", sa.Date()),
        sa.Column("next_review_on", sa.Date()),
        _money("box_total"),
        _money("cycle_total"),
        sa.Column("currency", sa.String(3), nullable=False, server_default="INR"),
        sa.Column("promo_code", sa.String(32)),
        _false("use_points"),
        _false("consent"),
        _when("consent_at"),
        _false("opted_out"),
        _when("activated_at"),
        _when("paused_at"),
        _when("cancelled_at"),
        sa.Column("cancel_reason", sa.String(200)),
        _when("closed_at"),
        sa.Column("closed_reason", sa.String(120)),
        _false("needs_team"),
        sa.Column("team_reason", sa.String(300)),
        _when("team_since"),
        _false("with_team"),
        _when("last_inbound_at"),
        _when("last_outbound_at"),
        _when("last_activity_at"),
        *_stamps(),
    )
    op.create_index("ix_snack_subscriptions_number", "snack_subscriptions", ["number"],
                    unique=True)
    op.create_index("ix_snack_subscriptions_token", "snack_subscriptions", ["token"],
                    unique=True)
    for column in ("whatsapp_number", "stage", "status", "outlet_id", "next_delivery_on",
                   "next_review_on", "closed_at", "needs_team", "last_activity_at"):
        op.create_index(f"ix_snack_subscriptions_{column}", "snack_subscriptions", [column])

    op.create_table(
        "snack_cycles",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("subscription_id", sa.Uuid(),
                  sa.ForeignKey("snack_subscriptions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="draft"),
        sa.Column("starts_on", sa.Date()),
        sa.Column("ends_on", sa.Date()),
        sa.Column("review_on", sa.Date()),
        sa.Column("cutoff_on", sa.Date()),
        _json("dates", "[]"),
        sa.Column("time_slot", sa.String(40)),
        _json("items", "[]"),
        _money("box_total"),
        _money("subtotal"),
        _money("plan_discount"),
        _money("discount"),
        sa.Column("promo_code", sa.String(32)),
        sa.Column("promo_title", sa.String(120)),
        sa.Column("points_used", sa.Integer(), nullable=False, server_default="0"),
        _money("points_value"),
        _money("delivery_fee"),
        _money("total"),
        sa.Column("currency", sa.String(3), nullable=False, server_default="INR"),
        _when("confirmed_at"),
        _when("reminded_at"),
        _when("pay_reminded_at"),
        sa.Column("payment_status", sa.String(20), nullable=False,
                  server_default="not_started"),
        sa.Column("payment_link_id", sa.String(120)),
        sa.Column("checkout_url", sa.Text()),
        _when("payment_link_expires_at"),
        _when("payment_requested_at"),
        sa.Column("payment_id", sa.String(120)),
        _when("paid_at"),
        sa.Column("amount_paid", sa.Numeric(12, 2)),
        _false("test_payment"),
        *_stamps(),
    )
    for column in ("subscription_id", "status", "starts_on", "review_on", "cutoff_on",
                   "promo_code", "payment_status", "payment_link_id", "paid_at"):
        op.create_index(f"ix_snack_cycles_{column}", "snack_cycles", [column])

    op.create_table(
        "snack_deliveries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("subscription_id", sa.Uuid(),
                  sa.ForeignKey("snack_subscriptions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("cycle_id", sa.Uuid(),
                  sa.ForeignKey("snack_cycles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False, unique=True),
        sa.Column("number", sa.String(24), nullable=False),
        sa.Column("deliver_on", sa.Date(), nullable=False),
        sa.Column("time_slot", sa.String(40)),
        sa.Column("status", sa.String(12), nullable=False, server_default="confirmed"),
        _json("status_times", "{}"),
        sa.Column("outlet_id", sa.Uuid(), sa.ForeignKey("outlets.id", ondelete="SET NULL")),
        sa.Column("outlet_name", sa.String(120)),
        _json("items", "[]"),
        sa.Column("address", sa.String(400)),
        _money("amount"),
        _money("kitchen_amount"),
        _false("test"),
        *_stamps(),
    )
    op.create_index("ix_snack_deliveries_number", "snack_deliveries", ["number"], unique=True)
    for column in ("subscription_id", "cycle_id", "deliver_on", "status", "outlet_id"):
        op.create_index(f"ix_snack_deliveries_{column}", "snack_deliveries", [column])

    op.create_table(
        "snack_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("subscription_id", sa.Uuid(),
                  sa.ForeignKey("snack_subscriptions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("stage", sa.String(30)),
        sa.Column("detail", sa.String(800), nullable=False, server_default=""),
        _json("data", "{}"),
    )
    op.create_index("ix_snack_events_subscription_id", "snack_events", ["subscription_id"])
    op.create_index("ix_snack_events_at", "snack_events", ["at"])


def downgrade() -> None:
    op.drop_table("snack_events")
    op.drop_table("snack_deliveries")
    op.drop_table("snack_cycles")
    op.drop_table("snack_subscriptions")
