"""M8 qa_test_cases, qa_test_runs, qa_test_run_results, qa_defects, and qa_release_signoffs tables

Revision ID: f0b2d4e6a8c3
Revises: e9a1c3d5f7b2
Create Date: 2026-12-09 13:30:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "f0b2d4e6a8c3"
down_revision: Union[str, None] = "e9a1c3d5f7b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_insp().get_table_names())


def _indexes(table: str) -> set[str]:
    return {i["name"] for i in _insp().get_indexes(table)}


def upgrade() -> None:
    tables = _tables()
    if "qa_test_cases" not in tables:
        op.create_table(
            "qa_test_cases",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("work_unit_id", UUID, sa.ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True),
            sa.Column("requirement_id", UUID, sa.ForeignKey("dev_requirements.id", ondelete="SET NULL"), nullable=True),
            sa.Column("case_key", sa.String(50), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("preconditions", sa.Text(), nullable=True),
            sa.Column("steps", sa.JSON(), nullable=False),
            sa.Column("expected_result", sa.Text(), nullable=True),
            sa.Column("priority", sa.String(20), nullable=False, server_default="medium"),
            sa.Column("case_type", sa.String(30), nullable=False, server_default="functional"),
            sa.Column("status", sa.String(30), nullable=False, server_default="active"),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "case_key", name="uq_qa_test_cases_org_key"),
        )
    idx_tc = _indexes("qa_test_cases")
    for name, cols in (
        ("ix_qa_test_cases_organization_id", ["organization_id"]),
        ("ix_qa_test_cases_work_unit_id", ["work_unit_id"]),
        ("ix_qa_test_cases_requirement_id", ["requirement_id"]),
        ("ix_qa_test_cases_case_key", ["case_key"]),
        ("ix_qa_test_cases_status", ["status"]),
    ):
        if name not in idx_tc:
            op.create_index(name, "qa_test_cases", cols)

    if "qa_test_runs" not in tables:
        op.create_table(
            "qa_test_runs",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("work_unit_id", UUID, sa.ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True),
            sa.Column("release_id", UUID, sa.ForeignKey("dev_releases.id", ondelete="SET NULL"), nullable=True),
            sa.Column("run_no", sa.String(50), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("environment", sa.String(30), nullable=False, server_default="staging"),
            sa.Column("status", sa.String(30), nullable=False, server_default="planned"),
            sa.Column("executed_by", UUID, nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "run_no", name="uq_qa_test_runs_org_no"),
        )
    idx_tr = _indexes("qa_test_runs")
    for name, cols in (
        ("ix_qa_test_runs_organization_id", ["organization_id"]),
        ("ix_qa_test_runs_work_unit_id", ["work_unit_id"]),
        ("ix_qa_test_runs_release_id", ["release_id"]),
        ("ix_qa_test_runs_run_no", ["run_no"]),
        ("ix_qa_test_runs_status", ["status"]),
    ):
        if name not in idx_tr:
            op.create_index(name, "qa_test_runs", cols)

    if "qa_test_run_results" not in tables:
        op.create_table(
            "qa_test_run_results",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("test_run_id", UUID, sa.ForeignKey("qa_test_runs.id", ondelete="CASCADE"), nullable=False),
            sa.Column("test_case_id", UUID, sa.ForeignKey("qa_test_cases.id", ondelete="CASCADE"), nullable=False),
            sa.Column("outcome", sa.String(30), nullable=False, server_default="pending"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("executed_by", UUID, nullable=True),
            sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("test_run_id", "test_case_id", name="uq_qa_run_case"),
        )
    idx_rr = _indexes("qa_test_run_results")
    for name, cols in (
        ("ix_qa_test_run_results_test_run_id", ["test_run_id"]),
        ("ix_qa_test_run_results_test_case_id", ["test_case_id"]),
    ):
        if name not in idx_rr:
            op.create_index(name, "qa_test_run_results", cols)

    if "qa_defects" not in tables:
        op.create_table(
            "qa_defects",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("work_unit_id", UUID, sa.ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True),
            sa.Column("test_run_id", UUID, sa.ForeignKey("qa_test_runs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("test_case_id", UUID, sa.ForeignKey("qa_test_cases.id", ondelete="SET NULL"), nullable=True),
            sa.Column("release_id", UUID, sa.ForeignKey("dev_releases.id", ondelete="SET NULL"), nullable=True),
            sa.Column("defect_key", sa.String(50), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("severity", sa.String(20), nullable=False, server_default="major"),
            sa.Column("status", sa.String(30), nullable=False, server_default="open"),
            sa.Column("assignee_user_id", UUID, nullable=True),
            sa.Column("reported_by", UUID, nullable=True),
            sa.Column("resolution_notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "defect_key", name="uq_qa_defects_org_key"),
        )
    idx_df = _indexes("qa_defects")
    for name, cols in (
        ("ix_qa_defects_organization_id", ["organization_id"]),
        ("ix_qa_defects_work_unit_id", ["work_unit_id"]),
        ("ix_qa_defects_test_run_id", ["test_run_id"]),
        ("ix_qa_defects_test_case_id", ["test_case_id"]),
        ("ix_qa_defects_release_id", ["release_id"]),
        ("ix_qa_defects_defect_key", ["defect_key"]),
        ("ix_qa_defects_severity", ["severity"]),
        ("ix_qa_defects_status", ["status"]),
        ("ix_qa_defects_assignee_user_id", ["assignee_user_id"]),
    ):
        if name not in idx_df:
            op.create_index(name, "qa_defects", cols)

    if "qa_release_signoffs" not in tables:
        op.create_table(
            "qa_release_signoffs",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("release_id", UUID, sa.ForeignKey("dev_releases.id", ondelete="CASCADE"), nullable=False),
            sa.Column("decision", sa.String(30), nullable=False),
            sa.Column("passed_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("open_blocker_defects", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("signed_off_by", UUID, nullable=False),
            sa.Column("signed_off_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    idx_so = _indexes("qa_release_signoffs")
    for name, cols in (
        ("ix_qa_release_signoffs_organization_id", ["organization_id"]),
        ("ix_qa_release_signoffs_release_id", ["release_id"]),
    ):
        if name not in idx_so:
            op.create_index(name, "qa_release_signoffs", cols)


def downgrade() -> None:
    tables = _tables()
    for name in ("qa_release_signoffs", "qa_defects", "qa_test_run_results", "qa_test_runs", "qa_test_cases"):
        if name in tables:
            op.drop_table(name)
