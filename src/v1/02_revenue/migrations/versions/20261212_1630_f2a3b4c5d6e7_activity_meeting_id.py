"""Add meeting_id and unique (organization_id, meeting_id, subject_type, subject_id) to activities.

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
Create Date: 2026-12-12 16:30:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "f2a3b4c5d6e7"
down_revision: Union[str, None] = "e1f2a3b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _columns() -> set[str]:
    return {c["name"] for c in _insp().get_columns("activities")}


def _indexes() -> set[str]:
    return {i["name"] for i in _insp().get_indexes("activities")}


def _uniques() -> set[str]:
    return {c["name"] for c in _insp().get_unique_constraints("activities") if c.get("name")}


def upgrade() -> None:
    cols = _columns()
    uniques = _uniques()
    indexes = _indexes()

    if "meeting_id" not in cols or "uq_activities_meeting_subject" not in uniques:
        with op.batch_alter_table("activities") as batch:
            if "meeting_id" not in cols:
                batch.add_column(sa.Column("meeting_id", UUID, nullable=True))
            if "uq_activities_meeting_subject" not in uniques:
                batch.create_unique_constraint(
                    "uq_activities_meeting_subject",
                    ["organization_id", "meeting_id", "subject_type", "subject_id"],
                )

    if "ix_activities_meeting_id" not in _indexes():
        op.create_index("ix_activities_meeting_id", "activities", ["meeting_id"])


def downgrade() -> None:
    cols = _columns()
    uniques = _uniques()
    indexes = _indexes()

    if "ix_activities_meeting_id" in indexes:
        op.drop_index("ix_activities_meeting_id", table_name="activities")

    if "uq_activities_meeting_subject" in uniques or "meeting_id" in cols:
        with op.batch_alter_table("activities") as batch:
            if "uq_activities_meeting_subject" in uniques:
                batch.drop_constraint("uq_activities_meeting_subject", type_="unique")
            if "meeting_id" in cols:
                batch.drop_column("meeting_id")
