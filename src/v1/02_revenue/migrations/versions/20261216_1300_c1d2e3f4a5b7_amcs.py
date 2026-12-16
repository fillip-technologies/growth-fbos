"""Add amcs, amc_declines, and amc_covered_items tables.

Revision ID: c1d2e3f4a5b7
Revises: b0c1d2e3f4a6
Create Date: 2026-12-16 13:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "c1d2e3f4a5b7"
down_revision: Union[str, None] = "b0c1d2e3f4a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if "amcs" not in tables:
        op.create_table(
            "amcs",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("amc_no", sa.String(50), nullable=False),
            sa.Column("client_id", UUID, sa.ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("sale_contract_id", UUID, sa.ForeignKey("contracts.id", ondelete="SET NULL"), nullable=True),
            sa.Column("quotation_line_no", sa.Integer(), nullable=True),
            sa.Column("amc_contract_id", UUID, sa.ForeignKey("contracts.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("plan_id", UUID, sa.ForeignKey("amc_plans.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("plan_version_no", sa.Integer(), nullable=False),
            sa.Column("terms", sa.JSON(), nullable=False),
            sa.Column("start_date", sa.Date(), nullable=False),
            sa.Column("end_date", sa.Date(), nullable=False),
            sa.Column("price", sa.Numeric(15, 2), nullable=False),
            sa.Column("currency", sa.String(10), nullable=False, server_default="INR"),
            sa.Column("status", sa.String(20), nullable=False, server_default="pending_signature"),
            sa.Column("created_at_onboarding", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("previous_amc_id", UUID, sa.ForeignKey("amcs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("renewed_by_amc_id", UUID, sa.ForeignKey("amcs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("owner_user_id", UUID, nullable=True),
            sa.Column("attributes", sa.JSON(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("organization_id", "amc_no", name="uq_amcs_org_no"),
        )
        op.create_index("ix_amcs_organization_id", "amcs", ["organization_id"])
        op.create_index("ix_amcs_client_id", "amcs", ["client_id"])
        op.create_index("ix_amcs_sale_contract_id", "amcs", ["sale_contract_id"])
        op.create_index("ix_amcs_amc_contract_id", "amcs", ["amc_contract_id"])
        op.create_index("ix_amcs_plan_id", "amcs", ["plan_id"])
        op.create_index("ix_amcs_status", "amcs", ["status"])
        op.create_index("ix_amcs_owner_user_id", "amcs", ["owner_user_id"])

    if "amc_declines" not in tables:
        op.create_table(
            "amc_declines",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("client_id", UUID, sa.ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("sale_contract_id", UUID, sa.ForeignKey("contracts.id", ondelete="SET NULL"), nullable=True),
            sa.Column("quotation_line_no", sa.Integer(), nullable=False),
            sa.Column("offering_id", UUID, sa.ForeignKey("offerings.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("declined_on", sa.Date(), nullable=False),
            sa.Column("declined_by", UUID, nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("converted_amc_id", UUID, sa.ForeignKey("amcs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_amc_declines_organization_id", "amc_declines", ["organization_id"])
        op.create_index("ix_amc_declines_client_id", "amc_declines", ["client_id"])
        op.create_index("ix_amc_declines_sale_contract_id", "amc_declines", ["sale_contract_id"])

    if "amc_covered_items" not in tables:
        op.create_table(
            "amc_covered_items",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("amc_id", UUID, sa.ForeignKey("amcs.id", ondelete="CASCADE"), nullable=False),
            sa.Column("kind", sa.String(20), nullable=False, server_default="item"),
            sa.Column("inventory_device_id", UUID, nullable=True),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("serial_no", sa.String(120), nullable=True),
            sa.Column("model", sa.String(160), nullable=True),
            sa.Column("location", sa.String(255), nullable=True),
            sa.Column("added_on", sa.Date(), nullable=False),
            sa.Column("removed_on", sa.Date(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_amc_covered_items_organization_id", "amc_covered_items", ["organization_id"])
        op.create_index("ix_amc_covered_items_amc_id", "amc_covered_items", ["amc_id"])
        op.create_index("ix_amc_covered_items_inventory_device_id", "amc_covered_items", ["inventory_device_id"])


def downgrade() -> None:
    tables = _tables()
    if "amc_covered_items" in tables:
        op.drop_index("ix_amc_covered_items_inventory_device_id", table_name="amc_covered_items")
        op.drop_index("ix_amc_covered_items_amc_id", table_name="amc_covered_items")
        op.drop_index("ix_amc_covered_items_organization_id", table_name="amc_covered_items")
        op.drop_table("amc_covered_items")

    if "amc_declines" in tables:
        op.drop_index("ix_amc_declines_sale_contract_id", table_name="amc_declines")
        op.drop_index("ix_amc_declines_client_id", table_name="amc_declines")
        op.drop_index("ix_amc_declines_organization_id", table_name="amc_declines")
        op.drop_table("amc_declines")

    if "amcs" in tables:
        op.drop_index("ix_amcs_owner_user_id", table_name="amcs")
        op.drop_index("ix_amcs_status", table_name="amcs")
        op.drop_index("ix_amcs_plan_id", table_name="amcs")
        op.drop_index("ix_amcs_amc_contract_id", table_name="amcs")
        op.drop_index("ix_amcs_sale_contract_id", table_name="amcs")
        op.drop_index("ix_amcs_client_id", table_name="amcs")
        op.drop_index("ix_amcs_organization_id", table_name="amcs")
        op.drop_table("amcs")
