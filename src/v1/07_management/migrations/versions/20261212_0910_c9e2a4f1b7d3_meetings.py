"""meetings

Add meeting series, meetings, attendees, agenda items, decisions, action items,
and immutable minutes snapshots.

Revision ID: c9e2a4f1b7d3
Revises: 8b4d6e0f2c53
Create Date: 2026-12-12 09:10:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "c9e2a4f1b7d3"
down_revision: Union[str, None] = "8b4d6e0f2c53"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    existing = _tables()

    if "meeting_series" not in existing:
        op.create_table(
            "meeting_series",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("kind", sa.String(length=20), nullable=False),
            sa.Column("frequency", sa.String(length=20), nullable=False),
            sa.Column("interval", sa.Integer(), nullable=False),
            sa.Column("weekday", sa.Integer(), nullable=True),
            sa.Column("day_of_month", sa.Integer(), nullable=True),
            sa.Column("ends_on", sa.Date(), nullable=True),
            sa.Column("default_chair_user_id", UUID, nullable=False),
            sa.Column("default_minute_taker_user_id", UUID, nullable=True),
            sa.Column("default_attendees", sa.JSON(), nullable=False),
            sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
            sa.Column("created_by", UUID, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_meeting_series_organization_id"), "meeting_series", ["organization_id"], unique=False)

    if "meetings" not in existing:
        op.create_table(
            "meetings",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("code", sa.String(length=30), nullable=False),
            sa.Column("series_id", UUID, nullable=True),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("kind", sa.String(length=20), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("location", sa.String(length=255), nullable=True),
            sa.Column("meeting_link", sa.String(length=500), nullable=True),
            sa.Column("chair_user_id", UUID, nullable=False),
            sa.Column("minute_taker_user_id", UUID, nullable=True),
            sa.Column("organizer_user_id", UUID, nullable=False),
            sa.Column("client_id", UUID, nullable=True),
            sa.Column("related_type", sa.String(length=50), nullable=True),
            sa.Column("related_id", UUID, nullable=True),
            sa.Column("purpose", sa.Text(), nullable=True),
            sa.Column("cancel_reason", sa.Text(), nullable=True),
            sa.Column("other_business", sa.Text(), nullable=True),
            sa.Column("review_note", sa.Text(), nullable=True),
            sa.Column("current_minutes_version", sa.Integer(), server_default="0", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["series_id"], ["meeting_series.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "code", name="uq_meetings_org_code"),
        )
        op.create_index(op.f("ix_meetings_chair_user_id"), "meetings", ["chair_user_id"], unique=False)
        op.create_index(op.f("ix_meetings_client_id"), "meetings", ["client_id"], unique=False)
        op.create_index(op.f("ix_meetings_code"), "meetings", ["code"], unique=False)
        op.create_index(op.f("ix_meetings_kind"), "meetings", ["kind"], unique=False)
        op.create_index(op.f("ix_meetings_minute_taker_user_id"), "meetings", ["minute_taker_user_id"], unique=False)
        op.create_index(op.f("ix_meetings_organization_id"), "meetings", ["organization_id"], unique=False)
        op.create_index(op.f("ix_meetings_organizer_user_id"), "meetings", ["organizer_user_id"], unique=False)
        op.create_index(op.f("ix_meetings_related_id"), "meetings", ["related_id"], unique=False)
        op.create_index(op.f("ix_meetings_related_type"), "meetings", ["related_type"], unique=False)
        op.create_index(op.f("ix_meetings_series_id"), "meetings", ["series_id"], unique=False)
        op.create_index(op.f("ix_meetings_starts_at"), "meetings", ["starts_at"], unique=False)
        op.create_index(op.f("ix_meetings_status"), "meetings", ["status"], unique=False)

    if "meeting_attendees" not in existing:
        op.create_table(
            "meeting_attendees",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("meeting_id", UUID, nullable=False),
            sa.Column("user_id", UUID, nullable=True),
            sa.Column("external_name", sa.String(length=255), nullable=True),
            sa.Column("external_email", sa.String(length=255), nullable=True),
            sa.Column("external_company", sa.String(length=255), nullable=True),
            sa.Column("role", sa.String(length=20), nullable=False),
            sa.Column("attendance", sa.String(length=20), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["meeting_id"], ["meetings.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("meeting_id", "external_email", name="uq_meeting_attendees_meeting_email"),
            sa.UniqueConstraint("meeting_id", "user_id", name="uq_meeting_attendees_meeting_user"),
        )
        op.create_index(op.f("ix_meeting_attendees_meeting_id"), "meeting_attendees", ["meeting_id"], unique=False)
        op.create_index(
            op.f("ix_meeting_attendees_organization_id"), "meeting_attendees", ["organization_id"], unique=False
        )
        op.create_index(op.f("ix_meeting_attendees_user_id"), "meeting_attendees", ["user_id"], unique=False)

    if "meeting_agenda_items" not in existing:
        op.create_table(
            "meeting_agenda_items",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("meeting_id", UUID, nullable=False),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("presenter_user_id", UUID, nullable=True),
            sa.Column("duration_minutes", sa.Integer(), nullable=True),
            sa.Column("standing", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("proceedings", sa.Text(), nullable=True),
            sa.Column("carried_from_action_item_id", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["meeting_id"], ["meetings.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            op.f("ix_meeting_agenda_items_carried_from_action_item_id"),
            "meeting_agenda_items",
            ["carried_from_action_item_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_meeting_agenda_items_meeting_id"), "meeting_agenda_items", ["meeting_id"], unique=False
        )
        op.create_index(
            op.f("ix_meeting_agenda_items_organization_id"), "meeting_agenda_items", ["organization_id"], unique=False
        )

    if "meeting_decisions" not in existing:
        op.create_table(
            "meeting_decisions",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("meeting_id", UUID, nullable=False),
            sa.Column("agenda_item_id", UUID, nullable=True),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["agenda_item_id"], ["meeting_agenda_items.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["meeting_id"], ["meetings.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            op.f("ix_meeting_decisions_agenda_item_id"), "meeting_decisions", ["agenda_item_id"], unique=False
        )
        op.create_index(op.f("ix_meeting_decisions_meeting_id"), "meeting_decisions", ["meeting_id"], unique=False)
        op.create_index(
            op.f("ix_meeting_decisions_organization_id"), "meeting_decisions", ["organization_id"], unique=False
        )

    if "meeting_action_items" not in existing:
        op.create_table(
            "meeting_action_items",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("meeting_id", UUID, nullable=False),
            sa.Column("agenda_item_id", UUID, nullable=True),
            sa.Column("decision_id", UUID, nullable=True),
            sa.Column("description", sa.Text(), nullable=False),
            sa.Column("owner_user_id", UUID, nullable=True),
            sa.Column("owner_attendee_id", UUID, nullable=True),
            sa.Column("due_on", sa.Date(), nullable=True),
            sa.Column("priority", sa.String(length=2), server_default="p3", nullable=False),
            sa.Column("status", sa.String(length=20), server_default="open", nullable=False),
            sa.Column("closure_note", sa.Text(), nullable=True),
            sa.Column("delivery_task_id", UUID, nullable=True),
            sa.Column("task_sync", sa.String(length=20), server_default="none", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["agenda_item_id"], ["meeting_agenda_items.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["decision_id"], ["meeting_decisions.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["meeting_id"], ["meetings.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["owner_attendee_id"], ["meeting_attendees.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            op.f("ix_meeting_action_items_agenda_item_id"), "meeting_action_items", ["agenda_item_id"], unique=False
        )
        op.create_index(
            op.f("ix_meeting_action_items_decision_id"), "meeting_action_items", ["decision_id"], unique=False
        )
        op.create_index(
            op.f("ix_meeting_action_items_delivery_task_id"), "meeting_action_items", ["delivery_task_id"], unique=False
        )
        op.create_index(
            op.f("ix_meeting_action_items_meeting_id"), "meeting_action_items", ["meeting_id"], unique=False
        )
        op.create_index(
            op.f("ix_meeting_action_items_organization_id"), "meeting_action_items", ["organization_id"], unique=False
        )
        op.create_index(
            op.f("ix_meeting_action_items_owner_attendee_id"),
            "meeting_action_items",
            ["owner_attendee_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_meeting_action_items_owner_user_id"), "meeting_action_items", ["owner_user_id"], unique=False
        )
        op.create_index(op.f("ix_meeting_action_items_status"), "meeting_action_items", ["status"], unique=False)

    if "meeting_minutes" not in existing:
        op.create_table(
            "meeting_minutes",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("meeting_id", UUID, nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("snapshot", sa.JSON(), nullable=False),
            sa.Column("approved_by", UUID, nullable=False),
            sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("document_id", UUID, nullable=True),
            sa.Column("reopen_reason", sa.Text(), nullable=True),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("sent_to", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["meeting_id"], ["meetings.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("meeting_id", "version", name="uq_meeting_minutes_meeting_version"),
        )
        op.create_index(op.f("ix_meeting_minutes_document_id"), "meeting_minutes", ["document_id"], unique=False)
        op.create_index(op.f("ix_meeting_minutes_meeting_id"), "meeting_minutes", ["meeting_id"], unique=False)
        op.create_index(
            op.f("ix_meeting_minutes_organization_id"), "meeting_minutes", ["organization_id"], unique=False
        )


def downgrade() -> None:
    existing = _tables()
    for table_name in (
        "meeting_minutes",
        "meeting_action_items",
        "meeting_decisions",
        "meeting_agenda_items",
        "meeting_attendees",
        "meetings",
        "meeting_series",
    ):
        if table_name in existing:
            op.drop_table(table_name)
