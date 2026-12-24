"""lead_enrichments: Apollo details stored beside a lead

Revision ID: d5e6f7a8b9c0
Revises: a1b2c3d4e5f6
Create Date: 2026-12-28 09:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "d5e6f7a8b9c0"
down_revision: Union[str, None] = "a1b2c3d4e5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_insp().get_table_names())


def _indexes(table: str) -> set[str]:
    return {i["name"] for i in _insp().get_indexes(table)}


def upgrade() -> None:
    if "lead_enrichments" not in _tables():
        op.create_table(
            "lead_enrichments",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("lead_id", UUID, sa.ForeignKey("leads.id", ondelete="CASCADE"), nullable=False),
            sa.Column("title", sa.String(255), nullable=True),
            sa.Column("linkedin_url", sa.String(500), nullable=True),
            sa.Column("industry", sa.String(255), nullable=True),
            sa.Column("employee_count", sa.Integer(), nullable=True),
            sa.Column("website", sa.String(255), nullable=True),
            sa.Column("city", sa.String(100), nullable=True),
            sa.Column("region", sa.String(100), nullable=True),
            sa.Column("country", sa.String(2), nullable=True),
            sa.Column("email_status", sa.String(50), nullable=True),
            sa.Column("phone_status", sa.String(20), nullable=True),
            sa.Column("phone_request_id", sa.String(100), nullable=True),
            sa.Column("phone_block_reason", sa.String(20), nullable=True),
            sa.Column("enriched_at", sa.DateTime(), nullable=True),
            sa.Column("enriched_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("lead_id", name="uq_lead_enrichments_lead_id"),
        )
    indexes = _indexes("lead_enrichments")
    if "ix_lead_enrichments_organization_id" not in indexes:
        op.create_index("ix_lead_enrichments_organization_id", "lead_enrichments", ["organization_id"])
    if "ix_lead_enrichments_org_phone_status" not in indexes:
        op.create_index(
            "ix_lead_enrichments_org_phone_status", "lead_enrichments", ["organization_id", "phone_status"]
        )


def downgrade() -> None:
    if "lead_enrichments" in _tables():
        op.drop_table("lead_enrichments")
