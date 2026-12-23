"""Add subscription_invoice_mode and subscription_reminder_days to finance_settings (Money plan step 5.4/5.10).

Revision ID: f4b8d2e6a0c3
Revises: e3a7c1d5f9b2
Create Date: 2026-12-21 19:30:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f4b8d2e6a0c3"
down_revision: Union[str, None] = "e3a7c1d5f9b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("finance_settings") as batch:
        batch.add_column(sa.Column("subscription_invoice_mode", sa.String(length=20), server_default="draft", nullable=False))
        batch.add_column(sa.Column("subscription_reminder_days", sa.Integer(), server_default="30", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("finance_settings") as batch:
        batch.drop_column("subscription_reminder_days")
        batch.drop_column("subscription_invoice_mode")
