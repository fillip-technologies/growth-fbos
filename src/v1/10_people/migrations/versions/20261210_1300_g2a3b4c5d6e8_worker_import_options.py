"""add options JSON to worker_imports for attendance and extended import settings

Revision ID: g2a3b4c5d6e8
Revises: f1a2b3c4d5e7
Create Date: 2026-12-10 13:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "g2a3b4c5d6e8"
down_revision: Union[str, None] = "f1a2b3c4d5e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("worker_imports") as batch:
        batch.add_column(sa.Column("options", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("worker_imports") as batch:
        batch.drop_column("options")
