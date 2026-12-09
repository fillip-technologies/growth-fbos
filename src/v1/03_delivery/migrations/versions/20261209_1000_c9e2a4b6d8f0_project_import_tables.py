"""project_imports, project_import_rows, and work_units.external_ref for I1/I5 check-first CSV imports

Revision ID: c9e2a4b6d8f0
Revises: b7c9e1f3a5d6
Create Date: 2026-12-09 10:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "c9e2a4b6d8f0"
down_revision: Union[str, None] = "b7c9e1f3a5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_insp().get_table_names())


def _columns(table: str) -> set[str]:
    return {c["name"] for c in _insp().get_columns(table)}


def _constraints(table: str) -> set[str]:
    return {c["name"] for c in _insp().get_unique_constraints(table) if c.get("name")}


def _indexes(table: str) -> set[str]:
    return {i["name"] for i in _insp().get_indexes(table)}


def upgrade() -> None:
    cols = _columns("work_units")
    cons = _constraints("work_units")
    if "external_ref" not in cols or "uq_work_units_org_external_ref" not in cons:
        with op.batch_alter_table("work_units") as batch:
            if "external_ref" not in cols:
                batch.add_column(sa.Column("external_ref", sa.String(100), nullable=True))
            if "uq_work_units_org_external_ref" not in cons:
                batch.create_unique_constraint("uq_work_units_org_external_ref", ["organization_id", "external_ref"])

    tables = _tables()
    if "project_imports" not in tables:
        op.create_table(
            "project_imports",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("kind", sa.String(30), nullable=False, server_default="projects"),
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
    idx_imp = _indexes("project_imports")
    if "ix_project_imports_organization_id" not in idx_imp:
        op.create_index("ix_project_imports_organization_id", "project_imports", ["organization_id"])
    if "ix_project_imports_kind" not in idx_imp:
        op.create_index("ix_project_imports_kind", "project_imports", ["kind"])
    if "ix_project_imports_status" not in idx_imp:
        op.create_index("ix_project_imports_status", "project_imports", ["status"])

    if "project_import_rows" not in tables:
        op.create_table(
            "project_import_rows",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("import_id", UUID, sa.ForeignKey("project_imports.id", ondelete="CASCADE"), nullable=False),
            sa.Column("row_no", sa.Integer(), nullable=False),
            sa.Column("external_ref", sa.String(100), nullable=True),
            sa.Column("data", sa.JSON(), nullable=False),
            sa.Column("errors", sa.JSON(), nullable=False),
            sa.Column("warnings", sa.JSON(), nullable=False),
            sa.Column("action", sa.String(10), nullable=False),
            sa.Column("outcome", sa.String(10), nullable=True),
            sa.Column("work_unit_id", UUID, nullable=True),
            sa.Column("milestone_id", UUID, nullable=True),
            sa.UniqueConstraint("import_id", "row_no", name="uq_project_import_rows_row"),
        )
    idx_rows = _indexes("project_import_rows")
    if "ix_project_import_rows_import_id" not in idx_rows:
        op.create_index("ix_project_import_rows_import_id", "project_import_rows", ["import_id"])
    if "ix_project_import_rows_external_ref" not in idx_rows:
        op.create_index("ix_project_import_rows_external_ref", "project_import_rows", ["external_ref"])


def downgrade() -> None:
    tables = _tables()
    if "project_import_rows" in tables:
        op.drop_table("project_import_rows")
    if "project_imports" in tables:
        op.drop_table("project_imports")
    cols = _columns("work_units")
    cons = _constraints("work_units")
    if "external_ref" in cols or "uq_work_units_org_external_ref" in cons:
        with op.batch_alter_table("work_units") as batch:
            if "uq_work_units_org_external_ref" in cons:
                batch.drop_constraint("uq_work_units_org_external_ref", type_="unique")
            if "external_ref" in cols:
                batch.drop_column("external_ref")
