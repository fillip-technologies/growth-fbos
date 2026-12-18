"""add strategic goal perspective and committees

Revision ID: f6b7c8d9e0a1
Revises: e5a6b7c8d9f0
Create Date: 2026-12-17 12:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "f6b7c8d9e0a1"
down_revision: Union[str, None] = "e5a6b7c8d9f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table_name: str) -> set[str]:
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table_name)}


def upgrade() -> None:
    existing_tables = _tables()

    if "strategic_goals" in existing_tables and "perspective" not in _columns("strategic_goals"):
        op.add_column(
            "strategic_goals",
            sa.Column("perspective", sa.String(length=20), nullable=True),
        )
        op.create_index(op.f("ix_strategic_goals_perspective"), "strategic_goals", ["perspective"], unique=False)

    if "committees" not in existing_tables:
        op.create_table(
            "committees",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("code", sa.String(length=100), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("mandate", sa.Text(), nullable=True),
            sa.Column("kind", sa.String(length=20), server_default="management", nullable=False),
            sa.Column("meeting_frequency", sa.String(length=100), nullable=True),
            sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
            sa.Column("version", sa.Integer(), server_default="1", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "code", name="uq_committees_org_code"),
        )
        op.create_index(op.f("ix_committees_organization_id"), "committees", ["organization_id"], unique=False)
        op.create_index(op.f("ix_committees_code"), "committees", ["code"], unique=False)
        op.create_index(op.f("ix_committees_kind"), "committees", ["kind"], unique=False)
        op.create_index(op.f("ix_committees_status"), "committees", ["status"], unique=False)

    if "committee_members" not in existing_tables:
        op.create_table(
            "committee_members",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("committee_id", UUID, nullable=False),
            sa.Column("user_id", UUID, nullable=False),
            sa.Column("role", sa.String(length=20), server_default="member", nullable=False),
            sa.Column("from_date", sa.Date(), nullable=False),
            sa.Column("to_date", sa.Date(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["committee_id"], ["committees.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_committee_members_organization_id"), "committee_members", ["organization_id"], unique=False)
        op.create_index(op.f("ix_committee_members_committee_id"), "committee_members", ["committee_id"], unique=False)
        op.create_index(op.f("ix_committee_members_user_id"), "committee_members", ["user_id"], unique=False)


def downgrade() -> None:
    existing_tables = _tables()

    if "committee_members" in existing_tables:
        op.drop_index(op.f("ix_committee_members_user_id"), table_name="committee_members")
        op.drop_index(op.f("ix_committee_members_committee_id"), table_name="committee_members")
        op.drop_index(op.f("ix_committee_members_organization_id"), table_name="committee_members")
        op.drop_table("committee_members")

    if "committees" in existing_tables:
        op.drop_index(op.f("ix_committees_status"), table_name="committees")
        op.drop_index(op.f("ix_committees_kind"), table_name="committees")
        op.drop_index(op.f("ix_committees_code"), table_name="committees")
        op.drop_index(op.f("ix_committees_organization_id"), table_name="committees")
        op.drop_table("committees")

    if "strategic_goals" in existing_tables and "perspective" in _columns("strategic_goals"):
        op.drop_index(op.f("ix_strategic_goals_perspective"), table_name="strategic_goals")
        op.drop_column("strategic_goals", "perspective")
