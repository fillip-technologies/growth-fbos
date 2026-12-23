"""Team cost on a project: who, which days, what share of their time (data import plan, C1).

Revision ID: 8d4f0b2e6c93
Revises: 7c3e9a1d5b82
Create Date: 2026-12-26 09:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "8d4f0b2e6c93"
down_revision: Union[str, None] = "7c3e9a1d5b82"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "work_unit_team_costs",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("work_unit_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("worker_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=True),
        sa.Column("share_pct", sa.Numeric(5, 2), nullable=False),
        sa.Column("amount", sa.Numeric(15, 2), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("created_by", database.types.UUIDType(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["work_unit_id"], ["work_units.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("work_unit_id", "worker_id", "valid_from", name="uq_work_unit_team_costs_period"),
        sa.CheckConstraint("share_pct > 0 AND share_pct <= 100", name="ck_work_unit_team_costs_share"),
    )
    op.create_index("ix_work_unit_team_costs_organization_id", "work_unit_team_costs", ["organization_id"])
    op.create_index("ix_work_unit_team_costs_work_unit_id", "work_unit_team_costs", ["work_unit_id"])
    op.create_index("ix_work_unit_team_costs_worker_id", "work_unit_team_costs", ["worker_id"])


def downgrade() -> None:
    op.drop_table("work_unit_team_costs")
