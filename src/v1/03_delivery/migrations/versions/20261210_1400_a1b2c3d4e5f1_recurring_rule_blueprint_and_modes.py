"""recurring rules: blueprint, custom dates, holiday policy, after_done mode, assignee_rule, tasks.recurring_rule_id

Revision ID: a1b2c3d4e5f1
Revises: f0b2d4e6a8c3
Create Date: 2026-12-10 14:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "a1b2c3d4e5f1"
down_revision: Union[str, None] = "f0b2d4e6a8c3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("recurring_task_rules") as batch:
        batch.alter_column(
            "template_id",
            existing_type=database.types.UUIDType(length=36),
            nullable=True,
        )
        batch.alter_column(
            "rrule",
            existing_type=sa.String(length=255),
            type_=sa.String(length=500),
            nullable=True,
        )
        batch.add_column(sa.Column("blueprint", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("assignee_rule", sa.JSON(), nullable=True))
        batch.add_column(
            sa.Column("on_non_working_day", sa.String(length=20), nullable=False, server_default="move_next")
        )
        batch.add_column(
            sa.Column("mode", sa.String(length=20), nullable=False, server_default="schedule")
        )
        batch.add_column(sa.Column("rdates", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("created_by", database.types.UUIDType(length=36), nullable=True))
        batch.create_index("ix_recurring_task_rules_created_by", ["created_by"], unique=False)

    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("recurring_rule_id", database.types.UUIDType(length=36), nullable=True))
        batch.create_foreign_key(
            "fk_tasks_recurring_rule_id",
            "recurring_task_rules",
            ["recurring_rule_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_index("ix_tasks_recurring_rule_id", ["recurring_rule_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        batch.drop_constraint("fk_tasks_recurring_rule_id", type_="foreignkey")
        batch.drop_index("ix_tasks_recurring_rule_id")
        batch.drop_column("recurring_rule_id")

    with op.batch_alter_table("recurring_task_rules") as batch:
        batch.drop_index("ix_recurring_task_rules_created_by")
        batch.drop_column("created_by")
        batch.drop_column("rdates")
        batch.drop_column("mode")
        batch.drop_column("on_non_working_day")
        batch.drop_column("assignee_rule")
        batch.drop_column("blueprint")
        batch.alter_column(
            "rrule",
            existing_type=sa.String(length=500),
            type_=sa.String(length=255),
            nullable=False,
        )
        batch.alter_column(
            "template_id",
            existing_type=database.types.UUIDType(length=36),
            nullable=False,
        )
