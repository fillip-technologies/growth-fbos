"""Add version column to vendors for outbox ordering guard (Money R4.3).

Revision ID: d4e5f6a7b8c9
Revises: 1c49a176622d
Create Date: 2026-12-21 18:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d4e5f6a7b8c9"
down_revision: Union[str, None] = "1c49a176622d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set[str]:
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "version" not in _columns("vendors"):
        op.add_column(
            "vendors",
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        )


def downgrade() -> None:
    if "version" in _columns("vendors"):
        op.drop_column("vendors", "version")
