"""Books start date, and history-only payments and expenses (data import plan, step A1).

Revision ID: d1a4c8e2f6b3
Revises: c9e3a7f1b5d8
"""
from alembic import op
import sqlalchemy as sa

revision = "d1a4c8e2f6b3"
down_revision = "c9e3a7f1b5d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("finance_settings") as batch:
        batch.add_column(sa.Column("books_start_date", sa.Date(), nullable=True))
    with op.batch_alter_table("payments") as batch:
        batch.add_column(sa.Column("history_only", sa.Boolean(), nullable=False, server_default=sa.false()))
    with op.batch_alter_table("expenses") as batch:
        batch.add_column(sa.Column("history_only", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("expenses") as batch:
        batch.drop_column("history_only")
    with op.batch_alter_table("payments") as batch:
        batch.drop_column("history_only")
    with op.batch_alter_table("finance_settings") as batch:
        batch.drop_column("books_start_date")
