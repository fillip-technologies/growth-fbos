"""disciplinary cases and warning active period setting

Revision ID: n9b0c1d2e3f6
Revises: m8a9b0c1d2e5
Create Date: 2026-12-24 11:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "n9b0c1d2e3f6"
down_revision: Union[str, None] = "m8a9b0c1d2e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)

INDEXES = (
    "organization_id",
    "worker_id",
    "category",
    "status",
    "active_until",
    "created_at",
)


def upgrade() -> None:
    # The service creates missing tables when it starts, so the table or column may already be there.
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())

    if "disciplinary_cases" not in existing_tables:
        op.create_table(
            "disciplinary_cases",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("code", sa.String(length=30), nullable=False),
            sa.Column("category", sa.String(length=30), nullable=False),
            sa.Column("incident_date", sa.Date(), nullable=False),
            sa.Column("description", sa.Text(), nullable=False),
            sa.Column("internal_note", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("reported_by", UUID, nullable=False),
            sa.Column("reply_due_date", sa.Date(), nullable=True),
            sa.Column("notice_issued_by", UUID, nullable=True),
            sa.Column("notice_issued_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("reply_text", sa.Text(), nullable=True),
            sa.Column("replied_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("reply_recorded_by", UUID, nullable=True),
            sa.Column("decision", sa.String(length=30), nullable=True),
            sa.Column("decision_reason", sa.Text(), nullable=True),
            sa.Column("decided_by", UUID, nullable=True),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("active_months", sa.Integer(), nullable=True),
            sa.Column("warning_issued_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("active_until", sa.Date(), nullable=True),
            sa.Column("withdrawn_by", UUID, nullable=True),
            sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("withdraw_reason", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "code", name="uq_disciplinary_cases_org_code"),
        )
        for column in INDEXES:
            op.create_index(op.f(f"ix_disciplinary_cases_{column}"), "disciplinary_cases", [column], unique=False)

    if "people_settings" in existing_tables:
        existing_columns = {c["name"] for c in inspector.get_columns("people_settings")}
        if "warning_active_months" not in existing_columns:
            op.add_column(
                "people_settings",
                sa.Column("warning_active_months", sa.Integer(), nullable=False, server_default="12"),
            )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())
    if "people_settings" in existing_tables:
        existing_columns = {c["name"] for c in inspector.get_columns("people_settings")}
        if "warning_active_months" in existing_columns:
            with op.batch_alter_table("people_settings") as batch_op:
                batch_op.drop_column("warning_active_months")
    if "disciplinary_cases" in existing_tables:
        op.drop_table("disciplinary_cases")
