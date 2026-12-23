"""Expense file imports and expenses' reference in the earlier system (data import plan, C2).

Revision ID: a9c1e5b7d3f2
Revises: f3c6e0a4b8d5
"""
from alembic import op
import sqlalchemy as sa

import database.types

revision = "a9c1e5b7d3f2"
down_revision = "f3c6e0a4b8d5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("expenses") as batch:
        batch.add_column(sa.Column("external_ref", sa.String(length=100), nullable=True))
        batch.create_unique_constraint("uq_expenses_org_external_ref", ["organization_id", "external_ref"])
    op.create_table(
        "expense_imports",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("organization_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("file_name", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("total_rows", sa.Integer(), nullable=False),
        sa.Column("created", sa.Integer(), nullable=False),
        sa.Column("skipped", sa.Integer(), nullable=False),
        sa.Column("failure", sa.Text(), nullable=True),
        sa.Column("started_by", database.types.UUIDType(length=36), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_expense_imports_organization_id", "expense_imports", ["organization_id"])
    op.create_index("ix_expense_imports_status", "expense_imports", ["status"])
    op.create_table(
        "expense_import_rows",
        sa.Column("id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("import_id", database.types.UUIDType(length=36), nullable=False),
        sa.Column("row_no", sa.Integer(), nullable=False),
        sa.Column("external_ref", sa.String(length=100), nullable=True),
        sa.Column("fingerprint", sa.String(length=100), nullable=True),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("errors", sa.JSON(), nullable=False),
        sa.Column("warnings", sa.JSON(), nullable=False),
        sa.Column("action", sa.String(length=10), nullable=False),
        sa.Column("outcome", sa.String(length=10), nullable=True),
        sa.Column("skip_reason", sa.String(length=255), nullable=True),
        sa.Column("expense_id", database.types.UUIDType(length=36), nullable=True),
        sa.ForeignKeyConstraint(["import_id"], ["expense_imports.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("import_id", "row_no", name="uq_expense_import_rows_row"),
    )
    op.create_index("ix_expense_import_rows_import_id", "expense_import_rows", ["import_id"])
    op.create_index("ix_expense_import_rows_external_ref", "expense_import_rows", ["external_ref"])
    op.create_index("ix_expense_import_rows_fingerprint", "expense_import_rows", ["fingerprint"])


def downgrade() -> None:
    op.drop_table("expense_import_rows")
    op.drop_table("expense_imports")
    with op.batch_alter_table("expenses") as batch:
        batch.drop_constraint("uq_expenses_org_external_ref", type_="unique")
        batch.drop_column("external_ref")
