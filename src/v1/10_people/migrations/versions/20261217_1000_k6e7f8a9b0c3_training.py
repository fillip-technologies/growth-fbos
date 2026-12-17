"""training: courses, sessions, training needs, and enrolments with certificates

Revision ID: k6e7f8a9b0c3
Revises: j5d6e7f8a9b2
Create Date: 2026-12-17 10:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "k6e7f8a9b0c3"
down_revision: Union[str, None] = "j5d6e7f8a9b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if "training_courses" not in existing:
        op.create_table(
            "training_courses",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("code", sa.String(length=100), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("category", sa.String(length=30), nullable=False),
            sa.Column("delivery", sa.String(length=30), nullable=False),
            sa.Column("provider", sa.String(length=255), nullable=True),
            sa.Column("duration_hours", sa.Numeric(6, 2), nullable=False),
            sa.Column("validity_months", sa.Integer(), nullable=True),
            sa.Column("skill_codes", sa.JSON(), nullable=False),
            sa.Column("link_url", sa.String(length=500), nullable=True),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("created_by", UUID, nullable=True),
            *_timestamps(),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", "code", name="uq_training_courses_org_code"),
        )
        for column in ("organization_id", "category", "status"):
            op.create_index(op.f(f"ix_training_courses_{column}"), "training_courses", [column], unique=False)

    if "training_sessions" not in existing:
        op.create_table(
            "training_sessions",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("course_id", UUID, nullable=False),
            sa.Column("title", sa.String(length=255), nullable=True),
            sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("location", sa.String(length=255), nullable=True),
            sa.Column("trainer_user_id", UUID, nullable=True),
            sa.Column("trainer_name", sa.String(length=255), nullable=True),
            sa.Column("capacity", sa.Integer(), nullable=True),
            sa.Column("unit_ids", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("cancellation_reason", sa.Text(), nullable=True),
            sa.Column("created_by", UUID, nullable=True),
            *_timestamps(),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(["course_id"], ["training_courses.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        for column in ("organization_id", "course_id", "starts_at", "trainer_user_id", "status"):
            op.create_index(op.f(f"ix_training_sessions_{column}"), "training_sessions", [column], unique=False)

    if "training_needs" not in existing:
        op.create_table(
            "training_needs",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("course_id", UUID, nullable=True),
            sa.Column("topic", sa.String(length=255), nullable=True),
            sa.Column("priority", sa.String(length=20), nullable=False),
            sa.Column("source", sa.String(length=30), nullable=False),
            sa.Column("appraisal_id", UUID, nullable=True),
            sa.Column("raised_by", UUID, nullable=False),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("closed_by_enrollment_id", UUID, nullable=True),
            sa.Column("closed_note", sa.Text(), nullable=True),
            sa.Column("due_by", sa.Date(), nullable=True),
            *_timestamps(),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(["appraisal_id"], ["appraisals.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["course_id"], ["training_courses.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        for column in ("organization_id", "worker_id", "course_id", "priority", "source", "appraisal_id", "status"):
            op.create_index(op.f(f"ix_training_needs_{column}"), "training_needs", [column], unique=False)

    if "training_enrollments" not in existing:
        op.create_table(
            "training_enrollments",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("session_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("user_id", UUID, nullable=True),
            sa.Column("unit_id", UUID, nullable=True),
            sa.Column("source", sa.String(length=20), nullable=False),
            sa.Column("need_id", UUID, nullable=True),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("nominated_by", UUID, nullable=True),
            sa.Column("score", sa.Numeric(5, 2), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("feedback_rating", sa.Integer(), nullable=True),
            sa.Column("feedback_comment", sa.Text(), nullable=True),
            sa.Column("certificate_number", sa.String(length=100), nullable=True),
            sa.Column("certificate_issued_on", sa.Date(), nullable=True),
            sa.Column("certificate_expires_on", sa.Date(), nullable=True),
            sa.Column("certificate_document_id", UUID, nullable=True),
            *_timestamps(),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(["need_id"], ["training_needs.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["session_id"], ["training_sessions.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("session_id", "worker_id", name="uq_training_enrollments_session_worker"),
        )
        for column in (
            "organization_id",
            "session_id",
            "worker_id",
            "user_id",
            "unit_id",
            "need_id",
            "status",
            "certificate_expires_on",
        ):
            op.create_index(op.f(f"ix_training_enrollments_{column}"), "training_enrollments", [column], unique=False)


def downgrade() -> None:
    for column in (
        "organization_id",
        "session_id",
        "worker_id",
        "user_id",
        "unit_id",
        "need_id",
        "status",
        "certificate_expires_on",
    ):
        op.drop_index(op.f(f"ix_training_enrollments_{column}"), table_name="training_enrollments")
    op.drop_table("training_enrollments")

    for column in ("organization_id", "worker_id", "course_id", "priority", "source", "appraisal_id", "status"):
        op.drop_index(op.f(f"ix_training_needs_{column}"), table_name="training_needs")
    op.drop_table("training_needs")

    for column in ("organization_id", "course_id", "starts_at", "trainer_user_id", "status"):
        op.drop_index(op.f(f"ix_training_sessions_{column}"), table_name="training_sessions")
    op.drop_table("training_sessions")

    for column in ("organization_id", "category", "status"):
        op.drop_index(op.f(f"ix_training_courses_{column}"), table_name="training_courses")
    op.drop_table("training_courses")
