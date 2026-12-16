"""Add amc_plans and amc_plan_versions tables.

Revision ID: a9b0c1d2e3f5
Revises: f8a9b0c1d2e4
Create Date: 2026-12-16 11:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "a9b0c1d2e3f5"
down_revision: Union[str, None] = "f8a9b0c1d2e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if "amc_plans" not in tables:
        op.create_table(
            "amc_plans",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("code", sa.String(50), nullable=False),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("billed_as_offering_id", UUID, sa.ForeignKey("offerings.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("current_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("status", sa.String(20), nullable=False, server_default="active"),
            sa.Column("attributes", sa.JSON(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("organization_id", "code", name="uq_amc_plans_org_code"),
        )
        op.create_index("ix_amc_plans_organization_id", "amc_plans", ["organization_id"])

    if "amc_plan_versions" not in tables:
        op.create_table(
            "amc_plan_versions",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("plan_id", UUID, sa.ForeignKey("amc_plans.id", ondelete="CASCADE"), nullable=False),
            sa.Column("version_no", sa.Integer(), nullable=False),
            sa.Column("terms", sa.JSON(), nullable=False),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("plan_id", "version_no", name="uq_amc_plan_versions_plan_ver"),
        )
        op.create_index("ix_amc_plan_versions_plan_id", "amc_plan_versions", ["plan_id"])


def downgrade() -> None:
    tables = _tables()
    if "amc_plan_versions" in tables:
        op.drop_index("ix_amc_plan_versions_plan_id", table_name="amc_plan_versions")
        op.drop_table("amc_plan_versions")
    if "amc_plans" in tables:
        op.drop_index("ix_amc_plans_organization_id", table_name="amc_plans")
        op.drop_table("amc_plans")
