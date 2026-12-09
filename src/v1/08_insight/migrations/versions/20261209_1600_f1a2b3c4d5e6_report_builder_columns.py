"""RB-3 report builder columns on report_definitions and report_runs

Revision ID: f1a2b3c4d5e6
Revises: e4a6c8d0f2b4
Create Date: 2026-12-09 16:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "f1a2b3c4d5e6"
down_revision: Union[str, None] = "e4a6c8d0f2b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_insp().get_table_names())


def _columns(table: str) -> set[str]:
    return {col["name"] for col in _insp().get_columns(table)}


def _indexes(table: str) -> set[str]:
    return {idx["name"] for idx in _insp().get_indexes(table)}


def upgrade() -> None:
    tables = _tables()

    if "report_definitions" not in tables:
        op.create_table(
            "report_definitions",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("code", sa.String(100), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("dataset", sa.String(100), nullable=False),
            sa.Column("columns", sa.JSON(), nullable=True),
            sa.Column("filters", sa.JSON(), nullable=True),
            sa.Column("parameters_schema", sa.JSON(), nullable=True),
            sa.Column("schedule_rule", sa.String(100), nullable=True),
            sa.UniqueConstraint("organization_id", "code", name="uq_report_definitions_org_code"),
        )
    else:
        cols = _columns("report_definitions")
        if "columns" not in cols:
            op.add_column("report_definitions", sa.Column("columns", sa.JSON(), nullable=True))
        if "filters" not in cols:
            op.add_column("report_definitions", sa.Column("filters", sa.JSON(), nullable=True))

    idx_defs = _indexes("report_definitions")
    for name, col_names in (
        ("ix_report_definitions_organization_id", ["organization_id"]),
        ("ix_report_definitions_code", ["code"]),
    ):
        if name not in idx_defs:
            op.create_index(name, "report_definitions", col_names)

    if "report_runs" not in tables:
        op.create_table(
            "report_runs",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("report_id", UUID, sa.ForeignKey("report_definitions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("requested_by", UUID, nullable=True),
            sa.Column("parameters", sa.JSON(), nullable=True),
            sa.Column("format", sa.String(20), nullable=False, server_default="csv"),
            sa.Column("status", sa.String(50), nullable=False, server_default="pending"),
            sa.Column("output_document_id", UUID, nullable=True),
            sa.Column("row_count", sa.Integer(), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        )
    else:
        cols = _columns("report_runs")
        if "format" not in cols:
            op.add_column("report_runs", sa.Column("format", sa.String(20), nullable=False, server_default="csv"))
        if "row_count" not in cols:
            op.add_column("report_runs", sa.Column("row_count", sa.Integer(), nullable=True))
        if "error" not in cols:
            op.add_column("report_runs", sa.Column("error", sa.Text(), nullable=True))
        if "claimed_at" not in cols:
            op.add_column("report_runs", sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))

    idx_runs = _indexes("report_runs")
    for name, col_names in (
        ("ix_report_runs_report_id", ["report_id"]),
        ("ix_report_runs_requested_by", ["requested_by"]),
        ("ix_report_runs_status", ["status"]),
        ("ix_report_runs_output_document_id", ["output_document_id"]),
    ):
        if name not in idx_runs:
            op.create_index(name, "report_runs", col_names)


def downgrade() -> None:
    tables = _tables()
    if "report_runs" in tables:
        cols = _columns("report_runs")
        for col in ("claimed_at", "error", "row_count", "format"):
            if col in cols:
                op.drop_column("report_runs", col)
    if "report_definitions" in tables:
        cols = _columns("report_definitions")
        for col in ("filters", "columns"):
            if col in cols:
                op.drop_column("report_definitions", col)
