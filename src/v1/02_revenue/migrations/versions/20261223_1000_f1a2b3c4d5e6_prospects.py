"""Add prospects, saved searches, country rules, do-not-contact entries and credit uses.

No foreign keys to other tables or services; `prospects.lead_id` is cleared by lead deletion.

Revision ID: f1a2b3c4d5e6
Revises: e0f1a2b3c4d5
Create Date: 2026-12-23 10:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision: str = "f1a2b3c4d5e6"
down_revision: Union[str, None] = "e0f1a2b3c4d5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = (
    "prospect_credit_uses",
    "prospect_do_not_contact",
    "prospect_country_rules",
    "prospect_searches",
    "prospects",
)


def _created() -> list[sa.Column]:
    return [sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now())]


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if "prospects" not in existing:
        op.create_table(
            "prospects",
            sa.Column("id", UUIDType, primary_key=True),
            sa.Column("organization_id", UUIDType, nullable=False),
            sa.Column("kind", sa.String(20), nullable=False),
            sa.Column("source", sa.String(30), nullable=False),
            sa.Column("source_ref", sa.String(191), nullable=False),
            sa.Column("company_name", sa.String(255), nullable=True),
            sa.Column("name_key", sa.String(255), nullable=False, server_default=""),
            sa.Column("registry_number", sa.String(100), nullable=True),
            sa.Column("jurisdiction", sa.String(50), nullable=True),
            sa.Column("country", sa.String(2), nullable=True),
            sa.Column("region", sa.String(100), nullable=True),
            sa.Column("city", sa.String(100), nullable=True),
            sa.Column("address", sa.String(500), nullable=True),
            sa.Column("postal_code", sa.String(20), nullable=True),
            sa.Column("time_zone", sa.String(64), nullable=True),
            sa.Column("language", sa.String(35), nullable=True),
            sa.Column("website", sa.String(255), nullable=True),
            sa.Column("domain", sa.String(255), nullable=True),
            sa.Column("industry", sa.String(255), nullable=True),
            sa.Column("employee_count", sa.Integer(), nullable=True),
            sa.Column("incorporated_on", sa.Date(), nullable=True),
            sa.Column("contact_name", sa.String(255), nullable=True),
            sa.Column("contact_title", sa.String(255), nullable=True),
            sa.Column("contact_email", sa.String(255), nullable=True),
            sa.Column("contact_phone", sa.String(20), nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="new"),
            sa.Column("owner_user_id", UUIDType, nullable=True),
            sa.Column("lead_id", UUIDType, nullable=True),
            sa.Column("reject_reason", sa.String(512), nullable=True),
            sa.Column("email_revealed_at", sa.DateTime(), nullable=True),
            sa.Column("phone_status", sa.String(20), nullable=True),
            sa.Column("phone_request_id", sa.String(100), nullable=True),
            sa.Column("details", sa.JSON(), nullable=True),
            *_created(),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.UniqueConstraint("organization_id", "source", "source_ref", name="uq_prospects_org_source_ref"),
        )
        op.create_index("ix_prospects_organization_id", "prospects", ["organization_id"])
        op.create_index("ix_prospects_incorporated_on", "prospects", ["incorporated_on"])
        op.create_index("ix_prospects_lead_id", "prospects", ["lead_id"])
        op.create_index("ix_prospects_org_status", "prospects", ["organization_id", "status"])
        op.create_index("ix_prospects_org_country", "prospects", ["organization_id", "country"])
        op.create_index("ix_prospects_org_name_key", "prospects", ["organization_id", "name_key"])
        op.create_index("ix_prospects_org_domain", "prospects", ["organization_id", "domain"])
        op.create_index("ix_prospects_org_registry", "prospects", ["organization_id", "registry_number"])
        op.create_index("ix_prospects_org_owner", "prospects", ["organization_id", "owner_user_id"])

    if "prospect_searches" not in existing:
        op.create_table(
            "prospect_searches",
            sa.Column("id", UUIDType, primary_key=True),
            sa.Column("organization_id", UUIDType, nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("source", sa.String(30), nullable=False),
            sa.Column("filters", sa.JSON(), nullable=False),
            sa.Column("created_by", UUIDType, nullable=False),
            *_created(),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_prospect_searches_organization_id", "prospect_searches", ["organization_id"])

    if "prospect_country_rules" not in existing:
        op.create_table(
            "prospect_country_rules",
            sa.Column("id", UUIDType, primary_key=True),
            sa.Column("organization_id", UUIDType, nullable=False),
            sa.Column("country", sa.String(2), nullable=False),
            sa.Column("rule", sa.String(20), nullable=False),
            sa.Column("note", sa.String(512), nullable=True),
            sa.Column("reviewed_by", UUIDType, nullable=False),
            sa.Column("reviewed_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("organization_id", "country", name="uq_prospect_country_rules_org_country"),
        )
        op.create_index("ix_prospect_country_rules_organization_id", "prospect_country_rules", ["organization_id"])

    if "prospect_do_not_contact" not in existing:
        op.create_table(
            "prospect_do_not_contact",
            sa.Column("id", UUIDType, primary_key=True),
            sa.Column("organization_id", UUIDType, nullable=False),
            sa.Column("kind", sa.String(10), nullable=False),
            sa.Column("value", sa.String(255), nullable=False),
            sa.Column("reason", sa.String(512), nullable=True),
            sa.Column("created_by", UUIDType, nullable=False),
            *_created(),
            sa.UniqueConstraint("organization_id", "kind", "value", name="uq_prospect_dnc_org_kind_value"),
        )
        op.create_index("ix_prospect_do_not_contact_organization_id", "prospect_do_not_contact", ["organization_id"])

    if "prospect_credit_uses" not in existing:
        op.create_table(
            "prospect_credit_uses",
            sa.Column("id", UUIDType, primary_key=True),
            sa.Column("organization_id", UUIDType, nullable=False),
            sa.Column("provider", sa.String(20), nullable=False),
            sa.Column("month", sa.String(7), nullable=False),
            sa.Column("kind", sa.String(10), nullable=False),
            sa.Column("reserved", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("spent", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("prospect_id", UUIDType, nullable=True),
            sa.Column("lead_id", UUIDType, nullable=True),
            sa.Column("actor_user_id", UUIDType, nullable=False),
            sa.Column("status", sa.String(10), nullable=False, server_default="reserved"),
            sa.Column("provider_request_id", sa.String(100), nullable=True),
            *_created(),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_prospect_credit_uses_organization_id", "prospect_credit_uses", ["organization_id"])
        op.create_index("ix_prospect_credit_uses_prospect_id", "prospect_credit_uses", ["prospect_id"])
        op.create_index("ix_prospect_credit_uses_lead_id", "prospect_credit_uses", ["lead_id"])
        op.create_index(
            "ix_prospect_credit_uses_org_month", "prospect_credit_uses", ["organization_id", "provider", "month"]
        )


def downgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    for table in TABLES:
        if table in existing:
            op.drop_table(table)
