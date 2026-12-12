"""add history_sync to meetings

Revision ID: e5a6b7c8d9f0
Revises: d4f1b2c3e5a6
Create Date: 2026-12-12 17:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e5a6b7c8d9f0"
down_revision: Union[str, None] = "d4f1b2c3e5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "meetings",
        sa.Column("history_sync", sa.String(length=20), server_default="none", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("meetings", "history_sync")
