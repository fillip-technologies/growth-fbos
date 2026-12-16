"""Add amc_settings_items for per-organization AMC building blocks.

Revision ID: f8a9b0c1d2e4
Revises: e7f8a9b0c1d3
Create Date: 2026-12-16 10:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "f8a9b0c1d2e4"
down_revision: Union[str, None] = "e7f8a9b0c1d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if "amc_settings_items" in _tables():
        return
    op.create_table(
        "amc_settings_items",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("organization_id", UUID, nullable=False),
        sa.Column("list_name", sa.String(30), nullable=False),
        sa.Column("key", sa.String(50), nullable=False),
        sa.Column("label", sa.String(120), nullable=False),
        sa.Column("unit", sa.String(20), nullable=True),
        sa.Column("counted_by", sa.String(20), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("sort", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("organization_id", "list_name", "key", name="uq_amc_settings_org_list_key"),
    )
    op.create_index("ix_amc_settings_items_organization_id", "amc_settings_items", ["organization_id"])
    op.create_index("ix_amc_settings_org_list", "amc_settings_items", ["organization_id", "list_name"])


def downgrade() -> None:
    if "amc_settings_items" not in _tables():
        return
    op.drop_index("ix_amc_settings_org_list", table_name="amc_settings_items")
    op.drop_index("ix_amc_settings_items_organization_id", table_name="amc_settings_items")
    op.drop_table("amc_settings_items")
