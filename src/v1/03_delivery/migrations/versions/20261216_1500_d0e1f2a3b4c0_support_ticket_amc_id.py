"""Add amc_id and AMC coverage columns to support_tickets.

Revision ID: d0e1f2a3b4c0
Revises: c9d0e1f2a3b9
Create Date: 2026-12-16 15:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "d0e1f2a3b4c0"
down_revision: Union[str, None] = "c9d0e1f2a3b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("support_tickets")}


def upgrade() -> None:
    cols = _columns()
    with op.batch_alter_table("support_tickets") as batch:
        if "amc_id" not in cols:
            batch.add_column(sa.Column("amc_id", UUID, nullable=True))
            batch.create_index("ix_support_tickets_amc_id", ["amc_id"])
        if "amc_no" not in cols:
            batch.add_column(sa.Column("amc_no", sa.String(50), nullable=True))
        if "amc_covered" not in cols:
            batch.add_column(sa.Column("amc_covered", sa.Boolean(), nullable=False, server_default=sa.false()))
        if "amc_over_limit" not in cols:
            batch.add_column(sa.Column("amc_over_limit", sa.Boolean(), nullable=False, server_default=sa.false()))
        if "amc_usage_kind" not in cols:
            batch.add_column(sa.Column("amc_usage_kind", sa.String(50), nullable=True))


def downgrade() -> None:
    cols = _columns()
    with op.batch_alter_table("support_tickets") as batch:
        for col in ("amc_usage_kind", "amc_over_limit", "amc_covered", "amc_no"):
            if col in cols:
                batch.drop_column(col)
        if "amc_id" in cols:
            batch.drop_index("ix_support_tickets_amc_id")
            batch.drop_column("amc_id")
