"""Budget lines name the ledger accounts their actuals come from (Money plan phase 8, P8-g).

Revision ID: a8c2e4f6b1d3
Revises: f6b7c8d9e0a1
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a8c2e4f6b1d3"
down_revision: Union[str, None] = "f6b7c8d9e0a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("budget_lines") as batch:
        batch.add_column(sa.Column("ledger_account_ids", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("budget_lines") as batch:
        batch.drop_column("ledger_account_ids")
