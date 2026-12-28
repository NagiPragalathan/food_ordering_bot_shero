"""Party Orders: each order's place in DST India's CRM (app/party/crm.py)

Revision ID: 0036_party_crm
Revises: 0035_admin_roles
Create Date: 2026-12-14
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0036_party_crm"
down_revision = "0035_admin_roles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("party_orders", sa.Column("crm_lead_id", sa.String(64), nullable=True))
    op.add_column("party_orders", sa.Column("crm_fingerprint", sa.String(64), nullable=True))
    op.add_column("party_orders", sa.Column("crm_synced_at", sa.DateTime(timezone=True),
                                            nullable=True))
    op.add_column("party_orders", sa.Column("crm_attempts", sa.Integer(), nullable=False,
                                            server_default=sa.text("0")))
    op.add_column("party_orders", sa.Column("crm_next_attempt_at", sa.DateTime(timezone=True),
                                            nullable=True))
    op.add_column("party_orders", sa.Column("crm_error", sa.String(500), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("party_orders") as table:
        for name in ("crm_error", "crm_next_attempt_at", "crm_attempts", "crm_synced_at",
                     "crm_fingerprint", "crm_lead_id"):
            table.drop_column(name)
