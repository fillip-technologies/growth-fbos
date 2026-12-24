"""education, certificates, extra documents and credential files

Revision ID: o0c1d2e3f4a7
Revises: n9b0c1d2e3f6
Create Date: 2026-12-24 12:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "o0c1d2e3f4a7"
down_revision: Union[str, None] = "n9b0c1d2e3f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _common_entry_columns() -> list[sa.Column]:
    return [
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("checked_by", UUID, nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("was_verified", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by", UUID, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("removed_by", UUID, nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    # The service creates missing tables when it starts, so skip any table already present.
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())

    if "worker_education" not in existing_tables:
        op.create_table(
            "worker_education",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("level", sa.String(length=30), nullable=False),
            sa.Column("institution", sa.String(length=255), nullable=False),
            sa.Column("board", sa.String(length=150), nullable=True),
            sa.Column("stream", sa.String(length=100), nullable=True),
            sa.Column("degree", sa.String(length=150), nullable=True),
            sa.Column("specialisation", sa.String(length=150), nullable=True),
            sa.Column("start_year", sa.Integer(), nullable=True),
            sa.Column("end_year", sa.Integer(), nullable=True),
            sa.Column("still_studying", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("marks_type", sa.String(length=20), nullable=True),
            sa.Column("marks_value", sa.Numeric(precision=6, scale=2), nullable=True),
            sa.Column("marks_out_of", sa.Numeric(precision=6, scale=2), nullable=True),
            sa.Column("roll_number", sa.String(length=100), nullable=True),
            *_common_entry_columns(),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        for column in ("organization_id", "worker_id", "level", "status", "removed_at"):
            op.create_index(op.f(f"ix_worker_education_{column}"), "worker_education", [column], unique=False)

    if "worker_certificates" not in existing_tables:
        op.create_table(
            "worker_certificates",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("issued_by", sa.String(length=255), nullable=True),
            sa.Column("certificate_number", sa.String(length=100), nullable=True),
            sa.Column("issued_on", sa.Date(), nullable=True),
            sa.Column("expires_on", sa.Date(), nullable=True),
            sa.Column("link", sa.String(length=500), nullable=True),
            *_common_entry_columns(),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        for column in ("organization_id", "worker_id", "status", "removed_at"):
            op.create_index(op.f(f"ix_worker_certificates_{column}"), "worker_certificates", [column], unique=False)

    if "worker_extra_documents" not in existing_tables:
        op.create_table(
            "worker_extra_documents",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("document_type", sa.String(length=30), nullable=False),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("issued_on", sa.Date(), nullable=True),
            sa.Column("expires_on", sa.Date(), nullable=True),
            sa.Column("hr_only", sa.Boolean(), nullable=False, server_default="0"),
            *_common_entry_columns(),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        for column in ("organization_id", "worker_id", "document_type", "status", "removed_at"):
            op.create_index(op.f(f"ix_worker_extra_documents_{column}"), "worker_extra_documents", [column], unique=False)

    if "worker_credential_files" not in existing_tables:
        op.create_table(
            "worker_credential_files",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("entry_kind", sa.String(length=20), nullable=False),
            sa.Column("entry_id", UUID, nullable=False),
            sa.Column("label", sa.String(length=40), nullable=False),
            sa.Column("file_name", sa.String(length=255), nullable=False),
            sa.Column("mime_type", sa.String(length=100), nullable=False),
            sa.Column("size", sa.Integer(), nullable=False),
            sa.Column("document_id", UUID, nullable=False),
            sa.Column("sha256", sa.String(length=64), nullable=False),
            sa.Column("was_verified", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("uploaded_by", UUID, nullable=False),
            sa.Column("uploaded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("removed_by", UUID, nullable=True),
            sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        for column in ("organization_id", "worker_id", "entry_id"):
            op.create_index(op.f(f"ix_worker_credential_files_{column}"), "worker_credential_files", [column], unique=False)
        op.create_index(
            "ix_worker_credential_files_entry",
            "worker_credential_files",
            ["organization_id", "entry_kind", "entry_id"],
            unique=False,
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())
    for table in ("worker_credential_files", "worker_extra_documents", "worker_certificates", "worker_education"):
        if table in existing_tables:
            op.drop_table(table)
