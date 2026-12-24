"""data_file_imports and data_file_import_parts: one uploaded file that holds several kinds of data

Revision ID: a1b2c3d4e5f6
Revises: b3c4d5e6f7a8
Create Date: 2026-12-27 09:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, None] = "b3c4d5e6f7a8"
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
    if "data_file_imports" not in tables:
        op.create_table(
            "data_file_imports",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("file_name", sa.String(255), nullable=False),
            sa.Column("total_rows", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="checking"),
            sa.Column("importing_since", sa.DateTime(), nullable=True),
            sa.Column("started_by", UUID, nullable=False),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        )
    if "ix_data_file_imports_organization_id" not in _indexes("data_file_imports"):
        op.create_index("ix_data_file_imports_organization_id", "data_file_imports", ["organization_id"])

    if "data_file_import_parts" not in tables:
        op.create_table(
            "data_file_import_parts",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("file_import_id", UUID, sa.ForeignKey("data_file_imports.id", ondelete="CASCADE"), nullable=False),
            sa.Column("kind", sa.String(20), nullable=False),
            sa.Column("row_count", sa.Integer(), nullable=False),
            sa.Column("import_id", UUID, nullable=False),
            sa.Column("attached_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("file_import_id", "kind", name="uq_data_file_import_parts_kind"),
        )
    if "ix_data_file_import_parts_file_import_id" not in _indexes("data_file_import_parts"):
        op.create_index("ix_data_file_import_parts_file_import_id", "data_file_import_parts", ["file_import_id"])


def downgrade() -> None:
    tables = _tables()
    if "data_file_import_parts" in tables:
        op.drop_table("data_file_import_parts")
    if "data_file_imports" in tables:
        op.drop_table("data_file_imports")
