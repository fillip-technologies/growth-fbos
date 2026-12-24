"""verification consents, checks and verification_required setting

Revision ID: p1d2e3f4a5b8
Revises: o0c1d2e3f4a7
Create Date: 2026-12-24 13:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "p1d2e3f4a5b8"
down_revision: Union[str, None] = "o0c1d2e3f4a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def upgrade() -> None:
    # The service creates missing tables when it starts, so skip tables/columns already present.
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())

    if "verification_consents" not in existing_tables:
        op.create_table(
            "verification_consents",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("wording_version", sa.String(length=40), nullable=False),
            sa.Column("method", sa.String(length=20), nullable=False),
            sa.Column("given_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("recorded_by", UUID, nullable=False),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("scan_document_id", UUID, nullable=True),
            sa.Column("scan_sha256", sa.String(length=64), nullable=True),
            sa.Column("scan_file_name", sa.String(length=255), nullable=True),
            sa.Column("scan_mime_type", sa.String(length=100), nullable=True),
            sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("withdrawn_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        for column in ("organization_id", "worker_id", "withdrawn_at"):
            op.create_index(
                op.f(f"ix_verification_consents_{column}"),
                "verification_consents",
                [column],
                unique=False,
            )

    if "verification_checks" not in existing_tables:
        op.create_table(
            "verification_checks",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("check_type", sa.String(length=30), nullable=False),
            sa.Column("item_key", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("item_version", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="open"),
            sa.Column("details", sa.JSON(), nullable=True),
            sa.Column("result_note", sa.Text(), nullable=True),
            sa.Column("proof_document_id", UUID, nullable=True),
            sa.Column("proof_sha256", sa.String(length=64), nullable=True),
            sa.Column("proof_file_name", sa.String(length=255), nullable=True),
            sa.Column("proof_mime_type", sa.String(length=100), nullable=True),
            sa.Column("checked_by", UUID, nullable=True),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("provider", sa.String(length=60), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "organization_id",
                "worker_id",
                "check_type",
                "item_key",
                name="uq_verification_checks_org_worker_type_item",
            ),
        )
        for column in ("organization_id", "worker_id", "check_type", "status"):
            op.create_index(
                op.f(f"ix_verification_checks_{column}"),
                "verification_checks",
                [column],
                unique=False,
            )

    if "people_settings" in existing_tables:
        existing_columns = {c["name"] for c in inspector.get_columns("people_settings")}
        if "verification_required" not in existing_columns:
            op.add_column(
                "people_settings",
                sa.Column("verification_required", sa.Boolean(), nullable=False, server_default="0"),
            )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())
    if "people_settings" in existing_tables:
        existing_columns = {c["name"] for c in inspector.get_columns("people_settings")}
        if "verification_required" in existing_columns:
            with op.batch_alter_table("people_settings") as batch_op:
                batch_op.drop_column("verification_required")
    for table in ("verification_checks", "verification_consents"):
        if table in existing_tables:
            op.drop_table(table)
