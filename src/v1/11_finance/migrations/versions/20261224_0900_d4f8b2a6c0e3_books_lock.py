"""Books lock date and its history (Money plan phase 8, step 8.1).

Revision ID: d4f8b2a6c0e3
Revises: c3e7a1f5d9b2
"""
from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision = "d4f8b2a6c0e3"
down_revision = "c3e7a1f5d9b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("finance_settings", sa.Column("books_locked_through", sa.Date(), nullable=True))
    op.create_table(
        "books_lock_history",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("organization_id", UUIDType, nullable=False),
        sa.Column("old_locked_through", sa.Date(), nullable=True),
        sa.Column("new_locked_through", sa.Date(), nullable=True),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("changed_by", UUIDType, nullable=False),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_books_lock_history_organization_id", "books_lock_history", ["organization_id"])


def downgrade() -> None:
    op.drop_table("books_lock_history")
    with op.batch_alter_table("finance_settings") as batch:
        batch.drop_column("books_locked_through")
