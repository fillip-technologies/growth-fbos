"""client_imports, client_import_rows, and clients.external_ref for I1/I4 check-first CSV imports

Revision ID: f1d9c3b5a7e4
Revises: e5a8c1f3b7d2
Create Date: 2026-12-09 10:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "f1d9c3b5a7e4"
down_revision: Union[str, None] = "e5a8c1f3b7d2"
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
    cols = _columns("clients")
    cons = _constraints("clients")
    if "external_ref" not in cols or "uq_clients_org_external_ref" not in cons:
        with op.batch_alter_table("clients") as batch:
            if "external_ref" not in cols:
                batch.add_column(sa.Column("external_ref", sa.String(100), nullable=True))
            if "uq_clients_org_external_ref" not in cons:
                batch.create_unique_constraint("uq_clients_org_external_ref", ["organization_id", "external_ref"])

    tables = _tables()
    if "client_imports" not in tables:
        op.create_table(
            "client_imports",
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
    idx_imp = _indexes("client_imports")
    if "ix_client_imports_organization_id" not in idx_imp:
        op.create_index("ix_client_imports_organization_id", "client_imports", ["organization_id"])
    if "ix_client_imports_status" not in idx_imp:
        op.create_index("ix_client_imports_status", "client_imports", ["status"])

    if "client_import_rows" not in tables:
        op.create_table(
            "client_import_rows",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("import_id", UUID, sa.ForeignKey("client_imports.id", ondelete="CASCADE"), nullable=False),
            sa.Column("row_no", sa.Integer(), nullable=False),
            sa.Column("external_ref", sa.String(100), nullable=True),
            sa.Column("data", sa.JSON(), nullable=False),
            sa.Column("errors", sa.JSON(), nullable=False),
            sa.Column("warnings", sa.JSON(), nullable=False),
            sa.Column("action", sa.String(10), nullable=False),
            sa.Column("outcome", sa.String(10), nullable=True),
            sa.Column("client_id", UUID, nullable=True),
            sa.UniqueConstraint("import_id", "row_no", name="uq_client_import_rows_row"),
        )
    idx_rows = _indexes("client_import_rows")
    if "ix_client_import_rows_import_id" not in idx_rows:
        op.create_index("ix_client_import_rows_import_id", "client_import_rows", ["import_id"])
    if "ix_client_import_rows_external_ref" not in idx_rows:
        op.create_index("ix_client_import_rows_external_ref", "client_import_rows", ["external_ref"])


def downgrade() -> None:
    tables = _tables()
    if "client_import_rows" in tables:
        op.drop_table("client_import_rows")
    if "client_imports" in tables:
        op.drop_table("client_imports")
    cols = _columns("clients")
    cons = _constraints("clients")
    if "external_ref" in cols or "uq_clients_org_external_ref" in cons:
        with op.batch_alter_table("clients") as batch:
            if "uq_clients_org_external_ref" in cons:
                batch.drop_constraint("uq_clients_org_external_ref", type_="unique")
            if "external_ref" in cols:
                batch.drop_column("external_ref")
