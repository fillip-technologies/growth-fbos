"""Add work_unit_stakeholders and work_unit_lessons tables.

Revision ID: f2a3b4c5d6e2
Revises: e1f2a3b4c5d1
Create Date: 2026-12-17 14:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "f2a3b4c5d6e2"
down_revision: Union[str, None] = "e1f2a3b4c5d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_insp().get_table_names())


def _indexes(table: str) -> set[str]:
    return {idx["name"] for idx in _insp().get_indexes(table)}


def upgrade() -> None:
    tables = _tables()

    if "work_unit_stakeholders" not in tables:
        op.create_table(
            "work_unit_stakeholders",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("work_unit_id", UUID, sa.ForeignKey("work_units.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", UUID, nullable=True),
            sa.Column("client_contact_id", UUID, nullable=True),
            sa.Column("name", sa.String(255), nullable=True),
            sa.Column("organisation", sa.String(255), nullable=True),
            sa.Column("email", sa.String(255), nullable=True),
            sa.Column("phone", sa.String(50), nullable=True),
            sa.Column("role", sa.String(255), nullable=True),
            sa.Column("influence", sa.String(20), nullable=False, server_default="medium"),
            sa.Column("interest", sa.String(20), nullable=False, server_default="medium"),
            sa.Column("how_to_keep_informed", sa.Text(), nullable=True),
            sa.Column("cadence", sa.String(30), nullable=False, server_default="monthly"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_by", UUID, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    s_idx = _indexes("work_unit_stakeholders")
    for name, cols in (
        ("ix_work_unit_stakeholders_organization_id", ["organization_id"]),
        ("ix_work_unit_stakeholders_work_unit_id", ["work_unit_id"]),
        ("ix_work_unit_stakeholders_user_id", ["user_id"]),
    ):
        if name not in s_idx:
            op.create_index(name, "work_unit_stakeholders", cols)

    if "work_unit_lessons" not in tables:
        op.create_table(
            "work_unit_lessons",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("work_unit_id", UUID, sa.ForeignKey("work_units.id", ondelete="CASCADE"), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("what_happened", sa.Text(), nullable=False),
            sa.Column("what_to_do_next_time", sa.Text(), nullable=False),
            sa.Column("category", sa.String(30), nullable=False, server_default="other"),
            sa.Column("kind", sa.String(20), nullable=False, server_default="went_well"),
            sa.Column("tags", sa.JSON(), nullable=False),
            sa.Column("author_user_id", UUID, nullable=False),
            sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    l_idx = _indexes("work_unit_lessons")
    for name, cols in (
        ("ix_work_unit_lessons_organization_id", ["organization_id"]),
        ("ix_work_unit_lessons_work_unit_id", ["work_unit_id"]),
        ("ix_work_unit_lessons_category", ["category"]),
        ("ix_work_unit_lessons_kind", ["kind"]),
        ("ix_work_unit_lessons_author_user_id", ["author_user_id"]),
        ("ix_work_unit_lessons_recorded_at", ["recorded_at"]),
    ):
        if name not in l_idx:
            op.create_index(name, "work_unit_lessons", cols)


def downgrade() -> None:
    tables = _tables()
    if "work_unit_lessons" in tables:
        for name in (
            "ix_work_unit_lessons_recorded_at",
            "ix_work_unit_lessons_author_user_id",
            "ix_work_unit_lessons_kind",
            "ix_work_unit_lessons_category",
            "ix_work_unit_lessons_work_unit_id",
            "ix_work_unit_lessons_organization_id",
        ):
            if name in _indexes("work_unit_lessons"):
                op.drop_index(name, table_name="work_unit_lessons")
        op.drop_table("work_unit_lessons")

    if "work_unit_stakeholders" in tables:
        for name in (
            "ix_work_unit_stakeholders_user_id",
            "ix_work_unit_stakeholders_work_unit_id",
            "ix_work_unit_stakeholders_organization_id",
        ):
            if name in _indexes("work_unit_stakeholders"):
                op.drop_index(name, table_name="work_unit_stakeholders")
        op.drop_table("work_unit_stakeholders")
