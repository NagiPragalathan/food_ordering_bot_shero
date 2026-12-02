"""Shero POS channel (SMO India): the stores, their dishes, and the calls log

Revision ID: 0028_pos_channel
Revises: 0027_sft_platform
Create Date: 2026-12-02
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0028_pos_channel"
down_revision = "0027_sft_platform"
branch_labels = None
depends_on = None


def _json(name: str, default: str | None) -> sa.Column:
    if default is None:
        return sa.Column(name, postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    return sa.Column(name, postgresql.JSONB(astext_type=sa.Text()), nullable=False,
                     server_default=sa.text(f"'{default}'"))


def _when(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def _stamps() -> list[sa.Column]:
    return [sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now())]


def upgrade() -> None:
    op.create_table(
        "pos_stores",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("outlet_id", sa.Uuid(), sa.ForeignKey("outlets.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("store_code", sa.String(60), nullable=False),
        sa.Column("ordering_enabled", sa.Boolean(), nullable=True),
        _json("operating_hours", None),
        sa.Column("min_prep_minutes", sa.Integer(), nullable=True),
        sa.Column("cuisine", sa.String(60), nullable=True),
        _json("categories", "[]"),
        _json("bill_components", "{}"),
        _when("menu_pushed_at"),
        _when("status_at"),
        _when("hours_at"),
        *_stamps(),
    )

    op.create_table(
        "pos_store_items",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("store_id", sa.Uuid(), sa.ForeignKey("pos_stores.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("code", sa.String(120), nullable=False),
        sa.Column("code_key", sa.String(120), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("price", sa.Numeric(10, 2), nullable=False),
        sa.Column("in_stock", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("food_type", sa.String(10), nullable=True),
        sa.Column("category_id", sa.String(60), nullable=True),
        _json("tax_ids", "[]"),
        _json("charge_ids", "[]"),
        sa.Column("offered", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("not_offered_reason", sa.String(80), nullable=True),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("menu_item_id", sa.Uuid(),
                  sa.ForeignKey("menu_items.id", ondelete="SET NULL"), nullable=True),
        *_stamps(),
        sa.UniqueConstraint("store_id", "code_key", name="uq_pos_store_items_code"),
    )
    op.create_index("ix_pos_store_items_store_id", "pos_store_items", ["store_id"])
    op.create_index("ix_pos_store_items_menu_item_id", "pos_store_items", ["menu_item_id"])

    op.create_table(
        "pos_calls",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("endpoint", sa.String(30), nullable=False),
        sa.Column("store_code", sa.String(60), nullable=True),
        sa.Column("order_number", sa.String(40), nullable=True),
        sa.Column("status", sa.String(40), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=False),
        sa.Column("message", sa.String(300), nullable=False),
        _json("details", "{}"),
    )
    op.create_index("ix_pos_calls_at", "pos_calls", ["at"])
    op.create_index("ix_pos_calls_order_number", "pos_calls", ["order_number"])


def downgrade() -> None:
    op.drop_table("pos_calls")
    op.drop_table("pos_store_items")
    op.drop_table("pos_stores")
