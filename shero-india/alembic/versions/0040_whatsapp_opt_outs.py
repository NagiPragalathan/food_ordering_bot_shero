"""whatsapp_opt_outs: numbers that said STOP; nothing is sent to them from
any flow until they say START (services/opt_out.py, 2 Jan 2027).

Done only if missing, so a re-run never fails: a failed migration stops the
app from starting.

Revision ID: 0040_whatsapp_opt_outs
Revises: 0039_party_save_consent
Create Date: 2027-01-02
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0040_whatsapp_opt_outs"
down_revision = "0039_party_save_consent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("whatsapp_opt_outs"):
        op.create_table(
            "whatsapp_opt_outs",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("phone_key", sa.String(10), nullable=False),
            sa.Column("whatsapp_number", sa.String(20), nullable=False),
            sa.Column("word", sa.String(40), nullable=False, server_default=""),
            sa.Column("channel_id", sa.String(64), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
        )
    op.create_index("ix_whatsapp_opt_outs_phone_key", "whatsapp_opt_outs", ["phone_key"],
                    unique=True, if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_whatsapp_opt_outs_phone_key", table_name="whatsapp_opt_outs",
                  if_exists=True)
    op.drop_table("whatsapp_opt_outs", if_exists=True)
