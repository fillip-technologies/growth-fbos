"""Add offerings.amc_requirement and offering_amc_options table.

Revision ID: b0c1d2e3f4a6
Revises: a9b0c1d2e3f5
Create Date: 2026-12-16 12:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "b0c1d2e3f4a6"
down_revision: Union[str, None] = "a9b0c1d2e3f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _offering_columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("offerings")}


def upgrade() -> None:
    if "amc_requirement" not in _offering_columns():
        with op.batch_alter_table("offerings") as batch:
            batch.add_column(sa.Column("amc_requirement", sa.String(10), nullable=False, server_default="none"))

    if "offering_amc_options" not in _tables():
        op.create_table(
            "offering_amc_options",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("offering_id", UUID, sa.ForeignKey("offerings.id", ondelete="CASCADE"), nullable=False),
            sa.Column("amc_plan_id", UUID, sa.ForeignKey("amc_plans.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("sort", sa.Integer(), nullable=False, server_default="0"),
            sa.UniqueConstraint("offering_id", "amc_plan_id", name="uq_offering_amc_options_off_plan"),
        )
        op.create_index("ix_offering_amc_options_offering_id", "offering_amc_options", ["offering_id"])
        op.create_index("ix_offering_amc_options_amc_plan_id", "offering_amc_options", ["amc_plan_id"])


def downgrade() -> None:
    if "offering_amc_options" in _tables():
        op.drop_index("ix_offering_amc_options_amc_plan_id", table_name="offering_amc_options")
        op.drop_index("ix_offering_amc_options_offering_id", table_name="offering_amc_options")
        op.drop_table("offering_amc_options")

    if "amc_requirement" in _offering_columns():
        with op.batch_alter_table("offerings") as batch:
            batch.drop_column("amc_requirement")
