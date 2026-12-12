"""add task_generation and stale_task_link_key to meeting_action_items

Revision ID: d4f1b2c3e5a6
Revises: c9e2a4f1b7d3
Create Date: 2026-12-12 15:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d4f1b2c3e5a6"
down_revision: Union[str, None] = "c9e2a4f1b7d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "meeting_action_items",
        sa.Column("task_generation", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "meeting_action_items",
        sa.Column("stale_task_link_key", sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("meeting_action_items", "stale_task_link_key")
    op.drop_column("meeting_action_items", "task_generation")
