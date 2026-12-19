"""party_orders.save_consent: after the feedback, the customer's answer to
"Shall we save your order details?" (True / False; NULL when not asked or not
answered). The owner's flow image, step 11: "Save for repeat / future events
(with consent)".

Every existing order keeps NULL. Done only if missing, so a re-run never
fails: a failed migration stops the app from starting.

Revision ID: 0039_party_save_consent
Revises: 0038_sweet_snacks
Create Date: 2026-12-19
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0039_party_save_consent"
down_revision = "0038_sweet_snacks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("party_orders"):
        return
    have = {c["name"] for c in inspector.get_columns("party_orders")}
    if "save_consent" not in have:
        op.add_column("party_orders", sa.Column("save_consent", sa.Boolean(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("party_orders") and "save_consent" in {
            c["name"] for c in inspector.get_columns("party_orders")}:
        with op.batch_alter_table("party_orders") as batch:
            batch.drop_column("save_consent")
