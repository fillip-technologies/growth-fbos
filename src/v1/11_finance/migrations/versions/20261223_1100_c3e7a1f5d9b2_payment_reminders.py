"""Payment reminders: company settings, customer opt-out, claimed stage (Money plan step 7.8).

Revision ID: c3e7a1f5d9b2
Revises: b2d6f0a4c8e1
Create Date: 2026-12-23 11:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c3e7a1f5d9b2"
down_revision: Union[str, None] = "b2d6f0a4c8e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "finance_settings",
        sa.Column("invoice_reminders_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("finance_settings", sa.Column("invoice_reminder_days", sa.JSON(), nullable=True))
    op.add_column(
        "customers", sa.Column("reminders_opted_out", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.add_column("invoices", sa.Column("reminder_offset", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("invoices", "reminder_offset")
    op.drop_column("customers", "reminders_opted_out")
    op.drop_column("finance_settings", "invoice_reminder_days")
    op.drop_column("finance_settings", "invoice_reminders_enabled")
