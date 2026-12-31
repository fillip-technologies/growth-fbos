"""Add full bank account details columns to vendors.

Revision ID: f9b5d1e7a3c0
Revises: e8a4c0d6f2b9
"""
from alembic import op
import sqlalchemy as sa

revision = "f9b5d1e7a3c0"
down_revision = "e8a4c0d6f2b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("vendors") as batch:
        batch.add_column(sa.Column("bank_name", sa.String(length=255), nullable=True))
        batch.add_column(sa.Column("account_holder_name", sa.String(length=255), nullable=True))
        batch.add_column(sa.Column("account_number_encrypted", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("vendors") as batch:
        batch.drop_column("account_number_encrypted")
        batch.drop_column("account_holder_name")
        batch.drop_column("bank_name")
