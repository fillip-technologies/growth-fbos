"""Add document_emails: invoice and statement emails sent to customers (Money plan step 7.7).

Revision ID: a1c5e9f3b7d2
Revises: f0b4d8e2a6c9
Create Date: 2026-12-22 20:30:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a1c5e9f3b7d2"
down_revision: Union[str, None] = "f0b4d8e2a6c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "document_emails",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("organization_id", sa.String(length=36), nullable=False),
        sa.Column("customer_id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("invoice_id", sa.String(length=36), nullable=True),
        sa.Column("period_from", sa.Date(), nullable=True),
        sa.Column("period_to", sa.Date(), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=True),
        sa.Column("to_addresses", sa.JSON(), nullable=False),
        sa.Column("cc_addresses", sa.JSON(), nullable=False),
        sa.Column("bcc_addresses", sa.JSON(), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("attachments", sa.JSON(), nullable=False),
        sa.Column("portal_url_included", sa.Boolean(), nullable=False),
        sa.Column("pay_link_url", sa.String(length=500), nullable=True),
        sa.Column("from_address", sa.String(length=255), nullable=True),
        sa.Column("from_name", sa.String(length=255), nullable=True),
        sa.Column("message_id", sa.String(length=255), nullable=True),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("sent_by", sa.String(length=36), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_document_emails_org_invoice", "document_emails", ["organization_id", "invoice_id"], unique=False)
    op.create_index("ix_document_emails_org_customer", "document_emails", ["organization_id", "customer_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_document_emails_org_customer", table_name="document_emails")
    op.drop_index("ix_document_emails_org_invoice", table_name="document_emails")
    op.drop_table("document_emails")
