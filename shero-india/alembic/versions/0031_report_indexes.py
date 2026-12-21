"""Indexes for the date-range reports (SFT Overview / Leads / Customers, the
dashboard, the Orders and Customers lists): every one filters or sorts on
these columns, and without an index each page read the whole table.

Each index is created only if missing, so a re-run (or a database that has
one already) never fails: a failed migration stops the app from starting.

Revision ID: 0031_report_indexes
Revises: 0030_party_courier
Create Date: 2026-12-07
"""
from __future__ import annotations

from alembic import op

revision = "0031_report_indexes"
down_revision = "0030_party_courier"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_sft_leads_created_at", "sft_leads", "created_at"),
    ("ix_sft_leads_paid_at", "sft_leads", "paid_at"),
    ("ix_sft_leads_updated_at", "sft_leads", "updated_at"),
    ("ix_sft_leads_link_sent_at", "sft_leads", "link_sent_at"),
    ("ix_customers_created_at", "customers", "created_at"),
    ("ix_orders_paid_at", "orders", "paid_at"),
    ("ix_orders_created_at", "orders", "created_at"),
)


def upgrade() -> None:
    for name, table, column in INDEXES:
        op.create_index(name, table, [column], if_not_exists=True)


def downgrade() -> None:
    for name, table, _column in reversed(INDEXES):
        op.drop_index(name, table_name=table, if_exists=True)
