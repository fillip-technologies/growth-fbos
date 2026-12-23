"""accounting_exports also records an export of a date range (Money plan phase 8, step 8.7).

Revision ID: a7c1e5d9f3b6
Revises: f6b0d4c8e2a5

Downgrading removes the range exports' history: the older table has nowhere to keep it.
"""
from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision = "a7c1e5d9f3b6"
down_revision = "f6b0d4c8e2a5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("accounting_exports") as batch:
        batch.alter_column("entity_id", existing_type=UUIDType, nullable=True)
        batch.add_column(sa.Column("period_from", sa.Date(), nullable=True))
        batch.add_column(sa.Column("period_to", sa.Date(), nullable=True))
        batch.add_column(sa.Column("entry_count", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("created_by", UUIDType, nullable=True))


def downgrade() -> None:
    op.execute("DELETE FROM accounting_exports WHERE entity_id IS NULL")
    with op.batch_alter_table("accounting_exports") as batch:
        batch.drop_column("created_by")
        batch.drop_column("entry_count")
        batch.drop_column("period_to")
        batch.drop_column("period_from")
        batch.alter_column("entity_id", existing_type=UUIDType, nullable=False)
