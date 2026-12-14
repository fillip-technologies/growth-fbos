"""Months of ongoing projects (retainer plan A2).

Adds work_unit_periods (one row per calendar month of an ongoing project) and tasks.period_id.
Nothing is back-filled: periods start from the month this ships.

Revision ID: f6a7b8c9d0e6
Revises: e5f6a7b8c9d5
Create Date: 2026-12-13 14:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "f6a7b8c9d0e6"
down_revision: Union[str, Sequence[str], None] = "e5f6a7b8c9d5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)
TASK_PERIOD_FK = "fk_tasks_period_id"


def upgrade() -> None:
    op.create_table(
        "work_unit_periods",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("organization_id", UUID, nullable=False),
        sa.Column("work_unit_id", UUID, sa.ForeignKey("work_units.id", ondelete="CASCADE"), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="open"),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("work_unit_id", "month", name="uq_work_unit_periods_unit_month"),
    )
    op.create_index("ix_work_unit_periods_organization_id", "work_unit_periods", ["organization_id"])
    op.create_index("ix_work_unit_periods_work_unit_id", "work_unit_periods", ["work_unit_id"])
    op.create_index("ix_work_unit_periods_status", "work_unit_periods", ["status"])
    with op.batch_alter_table("tasks", schema=None) as batch:
        batch.add_column(sa.Column("period_id", UUID, nullable=True))
        batch.create_index("ix_tasks_period_id", ["period_id"])
        batch.create_foreign_key(TASK_PERIOD_FK, "work_unit_periods", ["period_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    with op.batch_alter_table("tasks", schema=None) as batch:
        batch.drop_constraint(TASK_PERIOD_FK, type_="foreignkey")
        batch.drop_index("ix_tasks_period_id")
        batch.drop_column("period_id")
    op.drop_index("ix_work_unit_periods_status", table_name="work_unit_periods")
    op.drop_index("ix_work_unit_periods_work_unit_id", table_name="work_unit_periods")
    op.drop_index("ix_work_unit_periods_organization_id", table_name="work_unit_periods")
    op.drop_table("work_unit_periods")
