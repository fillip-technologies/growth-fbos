"""Where a template's repeating task puts its tasks (retainer plan A6).

Adds recurring_task_rules.milestone_id and board_column_id: a rule made from a template's
repeating task puts each task it makes last in that stage column of that milestone's board.

Revision ID: a7b8c9d0e1f7
Revises: f6a7b8c9d0e6
Create Date: 2026-12-13 16:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "a7b8c9d0e1f7"
down_revision: Union[str, Sequence[str], None] = "f6a7b8c9d0e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)
MILESTONE_FK = "fk_recurring_task_rules_milestone_id"
COLUMN_FK = "fk_recurring_task_rules_board_column_id"


def upgrade() -> None:
    with op.batch_alter_table("recurring_task_rules", schema=None) as batch:
        batch.add_column(sa.Column("milestone_id", UUID, nullable=True))
        batch.add_column(sa.Column("board_column_id", UUID, nullable=True))
        batch.create_index("ix_recurring_task_rules_milestone_id", ["milestone_id"])
        batch.create_foreign_key(MILESTONE_FK, "milestones", ["milestone_id"], ["id"], ondelete="SET NULL")
        batch.create_foreign_key(COLUMN_FK, "board_columns", ["board_column_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    with op.batch_alter_table("recurring_task_rules", schema=None) as batch:
        batch.drop_constraint(COLUMN_FK, type_="foreignkey")
        batch.drop_constraint(MILESTONE_FK, type_="foreignkey")
        batch.drop_index("ix_recurring_task_rules_milestone_id")
        batch.drop_column("board_column_id")
        batch.drop_column("milestone_id")
