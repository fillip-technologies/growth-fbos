"""Add customer_portal_links (Money plan step 7.6).

Revision ID: e9a3c7d1f5b8
Revises: d8f2b6c0e4a7
Create Date: 2026-12-22 19:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e9a3c7d1f5b8"
down_revision: Union[str, None] = "d8f2b6c0e4a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "customer_portal_links",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("organization_id", sa.String(length=36), nullable=False),
        sa.Column("customer_id", sa.String(length=36), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("token_encrypted", sa.Text(), nullable=False),
        sa.Column("token_preview", sa.String(length=8), nullable=False),
        sa.Column("created_by", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_by", sa.String(length=36), nullable=True),
        sa.Column("last_opened_at", sa.DateTime(), nullable=True),
        sa.Column("open_count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index("ix_customer_portal_links_organization_id", "customer_portal_links", ["organization_id"], unique=False)
    op.create_index(
        "ix_customer_portal_links_org_customer", "customer_portal_links", ["organization_id", "customer_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_customer_portal_links_org_customer", table_name="customer_portal_links")
    op.drop_index("ix_customer_portal_links_organization_id", table_name="customer_portal_links")
    op.drop_table("customer_portal_links")
