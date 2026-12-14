"""Make milestones.planned_date nullable and add milestones.ongoing.

Ongoing (retainer) project templates use ongoing workstream containers without a
target due date (`planned_date` is NULL and `ongoing` is true). Normal dated
milestones keep `ongoing` false and require `planned_date` at the service layer.

Revision ID: b8c9d0e1f2a8
Revises: a7b8c9d0e1f7
Create Date: 2026-12-14 10:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b8c9d0e1f2a8"
down_revision: Union[str, Sequence[str], None] = "a7b8c9d0e1f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("milestones", schema=None) as batch:
        batch.alter_column("planned_date", existing_type=sa.Date(), nullable=True)
        batch.add_column(sa.Column("ongoing", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE milestones
            SET planned_date = COALESCE(
                planned_start,
                (
                    SELECT COALESCE(planned_start, actual_start, DATE(created_at))
                    FROM work_units
                    WHERE work_units.id = milestones.work_unit_id
                ),
                CURRENT_DATE
            )
            WHERE planned_date IS NULL
            """
        )
    )
    with op.batch_alter_table("milestones", schema=None) as batch:
        batch.alter_column("planned_date", existing_type=sa.Date(), nullable=False)
        batch.drop_column("ongoing")
