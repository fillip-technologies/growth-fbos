"""Add payment_gateway_settings table and webhook_inbox.organization_id (Money plan step 7.1).

Revision ID: a5c9e3f7b1d4
Revises: f4b8d2e6a0c3
Create Date: 2026-12-22 11:20:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a5c9e3f7b1d4"
down_revision: Union[str, None] = "f4b8d2e6a0c3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "payment_gateway_settings",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("organization_id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=30), nullable=False),
        sa.Column("company_key", sa.String(length=64), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("key_id", sa.String(length=120), nullable=True),
        sa.Column("key_secret_encrypted", sa.Text(), nullable=True),
        sa.Column("webhook_secret_encrypted", sa.Text(), nullable=True),
        sa.Column("last_tested_at", sa.DateTime(), nullable=True),
        sa.Column("last_test_status", sa.String(length=20), nullable=True),
        sa.Column("last_test_error", sa.String(length=500), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("updated_by", sa.String(length=36), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "provider", name="uq_payment_gateway_org_provider"),
    )
    op.create_index("ix_payment_gateway_settings_organization_id", "payment_gateway_settings", ["organization_id"], unique=False)
    op.create_index("ix_payment_gateway_settings_company_key", "payment_gateway_settings", ["company_key"], unique=True)

    with op.batch_alter_table("webhook_inbox") as batch:
        batch.add_column(sa.Column("organization_id", sa.String(length=36), nullable=True))
        batch.create_index("ix_webhook_inbox_organization_id", ["organization_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("webhook_inbox") as batch:
        batch.drop_index("ix_webhook_inbox_organization_id")
        batch.drop_column("organization_id")

    op.drop_index("ix_payment_gateway_settings_company_key", table_name="payment_gateway_settings")
    op.drop_index("ix_payment_gateway_settings_organization_id", table_name="payment_gateway_settings")
    op.drop_table("payment_gateway_settings")
