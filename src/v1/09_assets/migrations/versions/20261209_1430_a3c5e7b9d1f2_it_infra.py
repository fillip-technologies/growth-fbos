"""M11 it_infra_resources and it_helpdesk_tickets tables

Revision ID: a3c5e7b9d1f2
Revises: 21ff4f661213
Create Date: 2026-12-09 14:30:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "a3c5e7b9d1f2"
down_revision: Union[str, None] = "21ff4f661213"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if "it_infra_resources" not in tables:
        op.create_table(
            "it_infra_resources",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("code", sa.String(50), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("resource_type", sa.String(50), nullable=False),
            sa.Column("environment", sa.String(50), nullable=False, server_default="production"),
            sa.Column("provider_name", sa.String(255), nullable=True),
            sa.Column("vendor_account_id", UUID, nullable=True),
            sa.Column("asset_id", UUID, nullable=True),
            sa.Column("hostname_or_domain", sa.String(255), nullable=True),
            sa.Column("ip_address", sa.String(64), nullable=True),
            sa.Column("region", sa.String(100), nullable=True),
            sa.Column("registrar_or_issuer", sa.String(255), nullable=True),
            sa.Column("owner_user_id", UUID, nullable=True),
            sa.Column("owner_unit_id", UUID, nullable=True),
            sa.Column("expires_at", sa.Date(), nullable=True),
            sa.Column("auto_renew", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("renewal_notice_days", sa.Integer(), nullable=False, server_default="30"),
            sa.Column("status", sa.String(50), nullable=False, server_default="active"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("metadata_json", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["vendor_account_id"], ["vendor_accounts.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="SET NULL"),
            sa.UniqueConstraint("organization_id", "code", name="uq_it_infra_resources_org_code"),
        )
        op.create_index("ix_it_infra_resources_organization_id", "it_infra_resources", ["organization_id"], unique=False)
        op.create_index("ix_it_infra_resources_org_type", "it_infra_resources", ["organization_id", "resource_type"], unique=False)
        op.create_index("ix_it_infra_resources_org_expires", "it_infra_resources", ["organization_id", "expires_at"], unique=False)

    if "it_helpdesk_tickets" not in tables:
        op.create_table(
            "it_helpdesk_tickets",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("ticket_no", sa.String(50), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("category", sa.String(50), nullable=False, server_default="hardware"),
            sa.Column("priority", sa.String(50), nullable=False, server_default="medium"),
            sa.Column("status", sa.String(50), nullable=False, server_default="open"),
            sa.Column("requester_user_id", UUID, nullable=False),
            sa.Column("assignee_user_id", UUID, nullable=True),
            sa.Column("asset_id", UUID, nullable=True),
            sa.Column("infra_resource_id", UUID, nullable=True),
            sa.Column("resolution_notes", sa.Text(), nullable=True),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["infra_resource_id"], ["it_infra_resources.id"], ondelete="SET NULL"),
            sa.UniqueConstraint("organization_id", "ticket_no", name="uq_it_helpdesk_tickets_org_no"),
        )
        op.create_index("ix_it_helpdesk_tickets_organization_id", "it_helpdesk_tickets", ["organization_id"], unique=False)
        op.create_index("ix_it_helpdesk_tickets_requester_user_id", "it_helpdesk_tickets", ["requester_user_id"], unique=False)
        op.create_index("ix_it_helpdesk_tickets_assignee_user_id", "it_helpdesk_tickets", ["assignee_user_id"], unique=False)
        op.create_index("ix_it_helpdesk_tickets_org_status", "it_helpdesk_tickets", ["organization_id", "status"], unique=False)


def downgrade() -> None:
    tables = _tables()
    if "it_helpdesk_tickets" in tables:
        op.drop_index("ix_it_helpdesk_tickets_org_status", table_name="it_helpdesk_tickets")
        op.drop_index("ix_it_helpdesk_tickets_assignee_user_id", table_name="it_helpdesk_tickets")
        op.drop_index("ix_it_helpdesk_tickets_requester_user_id", table_name="it_helpdesk_tickets")
        op.drop_index("ix_it_helpdesk_tickets_organization_id", table_name="it_helpdesk_tickets")
        op.drop_table("it_helpdesk_tickets")

    if "it_infra_resources" in tables:
        op.drop_index("ix_it_infra_resources_org_expires", table_name="it_infra_resources")
        op.drop_index("ix_it_infra_resources_org_type", table_name="it_infra_resources")
        op.drop_index("ix_it_infra_resources_organization_id", table_name="it_infra_resources")
        op.drop_table("it_infra_resources")
