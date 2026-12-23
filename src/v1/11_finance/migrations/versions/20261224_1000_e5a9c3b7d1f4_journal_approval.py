"""Manual journal approval: pending and rejected entries have no number (Money plan phase 8, step 8.2).

Revision ID: e5a9c3b7d1f4
Revises: d4f8b2a6c0e3

Downgrading removes entries still pending or rejected: they were never in the books and have no
number to keep.
"""
from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision = "e5a9c3b7d1f4"
down_revision = "d4f8b2a6c0e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "finance_settings",
        sa.Column("journal_approval_required", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    with op.batch_alter_table("journal_entries") as batch:
        batch.alter_column("entry_no", existing_type=sa.String(30), nullable=True)
        batch.add_column(sa.Column("rejected_by", UUIDType, nullable=True))
        batch.add_column(sa.Column("reject_reason", sa.String(500), nullable=True))
        batch.add_column(sa.Column("decided_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    not_in_books = "status IN ('pending', 'rejected')"
    op.execute(f"DELETE FROM journal_lines WHERE entry_id IN (SELECT id FROM journal_entries WHERE {not_in_books})")
    op.execute(f"DELETE FROM journal_entries WHERE {not_in_books}")
    with op.batch_alter_table("journal_entries") as batch:
        batch.drop_column("decided_at")
        batch.drop_column("reject_reason")
        batch.drop_column("rejected_by")
        batch.alter_column("entry_no", existing_type=sa.String(30), nullable=False)
    with op.batch_alter_table("finance_settings") as batch:
        batch.drop_column("journal_approval_required")
