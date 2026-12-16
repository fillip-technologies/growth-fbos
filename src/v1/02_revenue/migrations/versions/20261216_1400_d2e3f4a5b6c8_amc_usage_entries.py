"""Add amc_usage_entries table.

Revision ID: d2e3f4a5b6c8
Revises: c1d2e3f4a5b7
Create Date: 2026-12-16 14:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "d2e3f4a5b6c8"
down_revision: Union[str, None] = "c1d2e3f4a5b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if "amc_usage_entries" in _tables():
        return
    op.create_table(
        "amc_usage_entries",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("organization_id", UUID, nullable=False),
        sa.Column("amc_id", UUID, sa.ForeignKey("amcs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(50), nullable=False),
        sa.Column("quantity", sa.Numeric(12, 2), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("source_id", UUID, nullable=True),
        sa.Column("used_on", sa.Date(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("billable", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("billing_line_id", UUID, nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by", UUID, nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("amc_id", "source", "source_id", name="uq_amc_usage_source"),
    )
    op.create_index("ix_amc_usage_entries_organization_id", "amc_usage_entries", ["organization_id"])
    op.create_index("ix_amc_usage_entries_amc_id", "amc_usage_entries", ["amc_id"])


def downgrade() -> None:
    if "amc_usage_entries" not in _tables():
        return
    op.drop_index("ix_amc_usage_entries_amc_id", table_name="amc_usage_entries")
    op.drop_index("ix_amc_usage_entries_organization_id", table_name="amc_usage_entries")
    op.drop_table("amc_usage_entries")
