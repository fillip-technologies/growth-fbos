"""appraisals: cycles, one appraisal per person, the lines they are rated on

Revision ID: j5d6e7f8a9b2
Revises: i4c5d6e7f8a1
Create Date: 2026-12-16 12:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "j5d6e7f8a9b2"
down_revision: Union[str, None] = "i4c5d6e7f8a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    # People creates missing tables when it starts (`create_all`), so they may be there already.
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if "appraisal_cycles" not in existing:
        op.create_table(
            "appraisal_cycles",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("period_start", sa.Date(), nullable=False),
            sa.Column("period_end", sa.Date(), nullable=False),
            sa.Column("self_due", sa.Date(), nullable=True),
            sa.Column("manager_due", sa.Date(), nullable=True),
            sa.Column("review_due", sa.Date(), nullable=True),
            sa.Column("final_due", sa.Date(), nullable=True),
            sa.Column("duties_weight_pct", sa.Numeric(5, 2), nullable=False),
            sa.Column("unit_ids", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            *_timestamps(),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_appraisal_cycles_organization_id"), "appraisal_cycles", ["organization_id"], unique=False)
        op.create_index(op.f("ix_appraisal_cycles_status"), "appraisal_cycles", ["status"], unique=False)

    if "appraisals" not in existing:
        op.create_table(
            "appraisals",
            sa.Column("id", UUID, nullable=False),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("cycle_id", UUID, nullable=False),
            sa.Column("worker_id", UUID, nullable=False),
            sa.Column("employee_user_id", UUID, nullable=True),
            sa.Column("unit_id", UUID, nullable=True),
            sa.Column("job_title", sa.String(length=255), nullable=True),
            sa.Column("job_description_id", UUID, nullable=True),
            sa.Column("manager_user_id", UUID, nullable=True),
            sa.Column("reviewer_user_id", UUID, nullable=True),
            sa.Column("stage", sa.String(length=20), nullable=False),
            sa.Column("self_comment", sa.Text(), nullable=True),
            sa.Column("manager_comment", sa.Text(), nullable=True),
            sa.Column("review_comment", sa.Text(), nullable=True),
            sa.Column("hr_comment", sa.Text(), nullable=True),
            sa.Column("self_submitted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("manager_submitted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("reviewed_by", UUID, nullable=True),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("finished_by", UUID, nullable=True),
            sa.Column("score", sa.Numeric(4, 2), nullable=True),
            sa.Column("computed_rating", sa.Integer(), nullable=True),
            sa.Column("final_rating", sa.Integer(), nullable=True),
            sa.Column("calibration_reason", sa.Text(), nullable=True),
            sa.Column("compensation_revision_id", UUID, nullable=True),
            sa.Column("bonus_id", UUID, nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            *_timestamps(),
            sa.ForeignKeyConstraint(["cycle_id"], ["appraisal_cycles.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("cycle_id", "worker_id", name="uq_appraisals_cycle_worker"),
        )
        for column in ("organization_id", "cycle_id", "worker_id", "employee_user_id", "unit_id", "manager_user_id", "reviewer_user_id", "stage"):
            op.create_index(op.f(f"ix_appraisals_{column}"), "appraisals", [column], unique=False)

    if "appraisal_lines" not in existing:
        op.create_table(
            "appraisal_lines",
            sa.Column("id", UUID, nullable=False),
            sa.Column("appraisal_id", UUID, nullable=False),
            sa.Column("kind", sa.String(length=10), nullable=False),
            sa.Column("source_ref", sa.String(length=100), nullable=True),
            sa.Column("kpi_target_id", UUID, nullable=True),
            sa.Column("area", sa.String(length=255), nullable=True),
            sa.Column("title", sa.Text(), nullable=False),
            sa.Column("measure", sa.Text(), nullable=True),
            sa.Column("target", sa.Text(), nullable=True),
            sa.Column("weight", sa.Numeric(7, 2), nullable=False),
            sa.Column("self_rating", sa.Integer(), nullable=True),
            sa.Column("self_comment", sa.Text(), nullable=True),
            sa.Column("manager_rating", sa.Integer(), nullable=True),
            sa.Column("manager_comment", sa.Text(), nullable=True),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(["appraisal_id"], ["appraisals.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(op.f("ix_appraisal_lines_appraisal_id"), "appraisal_lines", ["appraisal_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_appraisal_lines_appraisal_id"), table_name="appraisal_lines")
    op.drop_table("appraisal_lines")
    for column in ("organization_id", "cycle_id", "worker_id", "employee_user_id", "unit_id", "manager_user_id", "reviewer_user_id", "stage"):
        op.drop_index(op.f(f"ix_appraisals_{column}"), table_name="appraisals")
    op.drop_table("appraisals")
    op.drop_index(op.f("ix_appraisal_cycles_status"), table_name="appraisal_cycles")
    op.drop_index(op.f("ix_appraisal_cycles_organization_id"), table_name="appraisal_cycles")
    op.drop_table("appraisal_cycles")
