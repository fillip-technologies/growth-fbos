"""org_unit_imports and org_unit_import_rows for I2 check-first departments CSV import

Revision ID: f2b4d6e8a0c1
Revises: e9a1c3d5f7b8
Create Date: 2026-12-09 11:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "f2b4d6e8a0c1"
down_revision: Union[str, None] = "e9a1c3d5f7b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_insp().get_table_names())


def _indexes(table: str) -> set[str]:
    return {i["name"] for i in _insp().get_indexes(table)}


def upgrade() -> None:
    tables = _tables()
    if "org_unit_imports" not in tables:
        op.create_table(
            "org_unit_imports",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("file_name", sa.String(255), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="checking"),
            sa.Column("total_rows", sa.Integer(), nullable=False),
            sa.Column("update_existing", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("skipped", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failure", sa.Text(), nullable=True),
            sa.Column("started_by", UUID, nullable=False),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        )
    idx_imp = _indexes("org_unit_imports")
    if "ix_org_unit_imports_organization_id" not in idx_imp:
        op.create_index("ix_org_unit_imports_organization_id", "org_unit_imports", ["organization_id"])
    if "ix_org_unit_imports_status" not in idx_imp:
        op.create_index("ix_org_unit_imports_status", "org_unit_imports", ["status"])

    if "org_unit_import_rows" not in tables:
        op.create_table(
            "org_unit_import_rows",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("import_id", UUID, sa.ForeignKey("org_unit_imports.id", ondelete="CASCADE"), nullable=False),
            sa.Column("row_no", sa.Integer(), nullable=False),
            sa.Column("external_ref", sa.String(100), nullable=True),
            sa.Column("data", sa.JSON(), nullable=False),
            sa.Column("errors", sa.JSON(), nullable=False),
            sa.Column("warnings", sa.JSON(), nullable=False),
            sa.Column("action", sa.String(10), nullable=False),
            sa.Column("outcome", sa.String(10), nullable=True),
            sa.Column("org_unit_id", UUID, nullable=True),
            sa.UniqueConstraint("import_id", "row_no", name="uq_org_unit_import_rows_row"),
        )
    idx_rows = _indexes("org_unit_import_rows")
    if "ix_org_unit_import_rows_import_id" not in idx_rows:
        op.create_index("ix_org_unit_import_rows_import_id", "org_unit_import_rows", ["import_id"])
    if "ix_org_unit_import_rows_external_ref" not in idx_rows:
        op.create_index("ix_org_unit_import_rows_external_ref", "org_unit_import_rows", ["external_ref"])


def downgrade() -> None:
    tables = _tables()
    if "org_unit_import_rows" in tables:
        op.drop_table("org_unit_import_rows")
    if "org_unit_imports" in tables:
        op.drop_table("org_unit_imports")
