"""hr letters: templates, letters and acknowledgements

Revision ID: m8a9b0c1d2e5
Revises: l7f8a9b0c1d4
Create Date: 2026-12-24 10:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "m8a9b0c1d2e5"
down_revision: Union[str, None] = "l7f8a9b0c1d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)

INDEXES = {
    "letter_templates": ("organization_id",),
    "hr_letters": ("organization_id", "worker_id", "letter_type", "status", "source_id", "replaces_id", "created_at"),
    "letter_acknowledgements": ("organization_id", "letter_id"),
}


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def _index(table: str) -> None:
    for column in INDEXES[table]:
        op.create_index(op.f(f"ix_{table}_{column}"), table, [column], unique=False)


def upgrade() -> None:
    # The service creates missing tables when it starts, so any of these may already be there.
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if "letter_templates" not in existing:
        op.create_table(
            "letter_templates",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("letter_type", sa.String(length=30), nullable=False),
            sa.Column("subject", sa.String(length=255), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("updated_by", UUID, nullable=True),
            *_timestamps(),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "letter_type", name="uq_letter_templates_org_type"),
        )
        _index("letter_templates")

    if "hr_letters" not in existing:
        op.create_table(
            "hr_letters",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("letter_type", sa.String(length=30), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("number", sa.String(length=50), nullable=True),
            sa.Column("subject", sa.String(length=255), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("fields", sa.JSON(), nullable=False),
            sa.Column("template_version", sa.Integer(), nullable=False),
            sa.Column("letter_date", sa.Date(), nullable=True),
            sa.Column("source_type", sa.String(length=40), nullable=True),
            sa.Column("source_id", UUID, nullable=True),
            sa.Column("live_key", sa.String(length=100), nullable=True),
            sa.Column("replaces_id", UUID, nullable=True),
            sa.Column("document_id", UUID, nullable=True),
            sa.Column("file_sha256", sa.String(length=64), nullable=True),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("issued_by", UUID, nullable=True),
            sa.Column("issued_at", sa.DateTime(timezone=True), nullable=True),
            *_timestamps(),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "number", name="uq_hr_letters_org_number"),
            sa.UniqueConstraint("organization_id", "live_key", name="uq_hr_letters_org_live_key"),
        )
        _index("hr_letters")

    if "letter_acknowledgements" not in existing:
        op.create_table(
            "letter_acknowledgements",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("letter_id", UUID, nullable=False),
            sa.Column("method", sa.String(length=20), nullable=False),
            sa.Column("recorded_by", UUID, nullable=False),
            sa.Column("file_sha256", sa.String(length=64), nullable=True),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("witness_name", sa.String(length=255), nullable=True),
            sa.Column("scan_document_id", UUID, nullable=True),
            sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["letter_id"], ["hr_letters.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("letter_id", "method", name="uq_letter_acknowledgements_letter_method"),
        )
        _index("letter_acknowledgements")


def downgrade() -> None:
    op.drop_table("letter_acknowledgements")
    op.drop_table("hr_letters")
    op.drop_table("letter_templates")
