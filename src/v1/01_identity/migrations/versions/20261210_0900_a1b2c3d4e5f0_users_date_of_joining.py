"""users.date_of_joining for automatic employee creation from employee logins (ES-1)

Revision ID: a1b2c3d4e5f0
Revises: f2b4d6e8a0c1
Create Date: 2026-12-10 09:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1b2c3d4e5f0"
down_revision: Union[str, None] = "f2b4d6e8a0c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "date_of_joining" not in _columns("users"):
        op.add_column("users", sa.Column("date_of_joining", sa.Date(), nullable=True))


def downgrade() -> None:
    if "date_of_joining" in _columns("users"):
        op.drop_column("users", "date_of_joining")
