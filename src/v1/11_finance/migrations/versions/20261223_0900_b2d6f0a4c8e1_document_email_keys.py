"""Add status and idempotency_key to document_emails so one send can't email twice (P7R.15).

Revision ID: b2d6f0a4c8e1
Revises: a1c5e9f3b7d2
Create Date: 2026-12-23 09:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b2d6f0a4c8e1"
down_revision: Union[str, None] = "a1c5e9f3b7d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Rows written before this were only written for emails that left.
    op.add_column("document_emails", sa.Column("status", sa.String(length=20), nullable=False, server_default="sent"))
    op.add_column("document_emails", sa.Column("idempotency_key", sa.String(length=100), nullable=True))
    op.create_index("uq_document_emails_org_key", "document_emails", ["organization_id", "idempotency_key"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_document_emails_org_key", table_name="document_emails")
    # Unsent attempts would read as sent emails without the status column.
    op.execute("DELETE FROM document_emails WHERE status <> 'sent'")
    op.drop_column("document_emails", "idempotency_key")
    op.drop_column("document_emails", "status")
