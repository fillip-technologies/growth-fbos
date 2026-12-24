"""Add prospect_provider_keys: each company's own encrypted provider keys and monthly limits.

Revision ID: c4d5e6f7a8b9
Revises: b3c4d5e6f7a8
Create Date: 2026-12-24 12:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision: str = "c4d5e6f7a8b9"
down_revision: Union[str, None] = "b3c4d5e6f7a8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if "prospect_provider_keys" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "prospect_provider_keys",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("organization_id", UUIDType, nullable=False),
        sa.Column("provider", sa.String(30), nullable=False),
        sa.Column("key_encrypted", sa.Text(), nullable=True),
        sa.Column("last4", sa.String(4), nullable=True),
        sa.Column("monthly_limit", sa.Integer(), nullable=True),
        sa.Column("updated_by", UUIDType, nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("organization_id", "provider", name="uq_prospect_provider_keys_org_provider"),
    )
    op.create_index("ix_prospect_provider_keys_organization_id", "prospect_provider_keys", ["organization_id"])


def downgrade() -> None:
    if "prospect_provider_keys" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_index("ix_prospect_provider_keys_organization_id", table_name="prospect_provider_keys")
        op.drop_table("prospect_provider_keys")
