"""Add payment_links table (Money plan step 7.4).

Revision ID: c7e1a5b9d3f6
Revises: b6d0f4a8c2e5
Create Date: 2026-12-22 14:45:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c7e1a5b9d3f6"
down_revision: Union[str, None] = "b6d0f4a8c2e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "payment_links",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("organization_id", sa.String(length=36), nullable=False),
        sa.Column("invoice_id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=30), nullable=False),
        sa.Column("provider_link_id", sa.String(length=120), nullable=False),
        sa.Column("short_url", sa.String(length=500), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("reference_id", sa.String(length=40), nullable=True),
        sa.Column("created_by", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("cancelled_at", sa.DateTime(), nullable=True),
        sa.Column("cancel_reason", sa.String(length=200), nullable=True),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_payment_links_organization_id", "payment_links", ["organization_id"], unique=False)
    op.create_index("ix_payment_links_invoice_id", "payment_links", ["invoice_id"], unique=False)
    op.create_index("ix_payment_links_provider_link_id", "payment_links", ["provider_link_id"], unique=True)
    op.create_index("ix_payment_links_org_invoice_status", "payment_links", ["organization_id", "invoice_id", "status"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_payment_links_org_invoice_status", table_name="payment_links")
    op.drop_index("ix_payment_links_provider_link_id", table_name="payment_links")
    op.drop_index("ix_payment_links_invoice_id", table_name="payment_links")
    op.drop_index("ix_payment_links_organization_id", table_name="payment_links")
    op.drop_table("payment_links")
