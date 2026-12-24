"""Payment and expense imports may take their projects from a projects import of the same file.

Revision ID: e8a4c0d6f2b9
Revises: a9c1e5b7d3f2
"""
from alembic import op
import sqlalchemy as sa

import database.types

revision = "e8a4c0d6f2b9"
down_revision = "a9c1e5b7d3f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("payment_imports", "expense_imports"):
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("project_import_id", database.types.UUIDType(length=36), nullable=True))


def downgrade() -> None:
    for table in ("expense_imports", "payment_imports"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("project_import_id")
