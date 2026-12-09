"""M7 dev_sprints, dev_requirements, and dev_releases tables

Revision ID: e9a1c3d5f7b2
Revises: d8f0a2c4e6b1
Create Date: 2026-12-09 13:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "e9a1c3d5f7b2"
down_revision: Union[str, None] = "d8f0a2c4e6b1"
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
    if "dev_sprints" not in tables:
        op.create_table(
            "dev_sprints",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("work_unit_id", UUID, sa.ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True),
            sa.Column("name", sa.String(150), nullable=False),
            sa.Column("goal", sa.Text(), nullable=True),
            sa.Column("start_date", sa.Date(), nullable=False),
            sa.Column("end_date", sa.Date(), nullable=False),
            sa.Column("status", sa.String(30), nullable=False, server_default="planned"),
            sa.Column("velocity_points", sa.Integer(), nullable=True),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    idx_sp = _indexes("dev_sprints")
    for name, cols in (
        ("ix_dev_sprints_organization_id", ["organization_id"]),
        ("ix_dev_sprints_work_unit_id", ["work_unit_id"]),
        ("ix_dev_sprints_status", ["status"]),
    ):
        if name not in idx_sp:
            op.create_index(name, "dev_sprints", cols)

    if "dev_requirements" not in tables:
        op.create_table(
            "dev_requirements",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("work_unit_id", UUID, sa.ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True),
            sa.Column("sprint_id", UUID, sa.ForeignKey("dev_sprints.id", ondelete="SET NULL"), nullable=True),
            sa.Column("req_key", sa.String(50), nullable=False),
            sa.Column("item_type", sa.String(30), nullable=False, server_default="requirement"),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("acceptance_criteria", sa.Text(), nullable=True),
            sa.Column("priority", sa.String(20), nullable=False, server_default="medium"),
            sa.Column("story_points", sa.Integer(), nullable=True),
            sa.Column("assignee_user_id", UUID, nullable=True),
            sa.Column("pr_url", sa.String(500), nullable=True),
            sa.Column("pr_status", sa.String(30), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="backlog"),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "req_key", name="uq_dev_requirements_org_key"),
        )
    idx_req = _indexes("dev_requirements")
    for name, cols in (
        ("ix_dev_requirements_organization_id", ["organization_id"]),
        ("ix_dev_requirements_work_unit_id", ["work_unit_id"]),
        ("ix_dev_requirements_sprint_id", ["sprint_id"]),
        ("ix_dev_requirements_req_key", ["req_key"]),
        ("ix_dev_requirements_assignee_user_id", ["assignee_user_id"]),
        ("ix_dev_requirements_status", ["status"]),
    ):
        if name not in idx_req:
            op.create_index(name, "dev_requirements", cols)

    if "dev_releases" not in tables:
        op.create_table(
            "dev_releases",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("work_unit_id", UUID, sa.ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True),
            sa.Column("sprint_id", UUID, sa.ForeignKey("dev_sprints.id", ondelete="SET NULL"), nullable=True),
            sa.Column("version_tag", sa.String(100), nullable=False),
            sa.Column("environment", sa.String(30), nullable=False, server_default="staging"),
            sa.Column("release_notes", sa.Text(), nullable=True),
            sa.Column("pr_links", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(30), nullable=False, server_default="draft"),
            sa.Column("deployed_by", UUID, nullable=True),
            sa.Column("deployed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    idx_rel = _indexes("dev_releases")
    for name, cols in (
        ("ix_dev_releases_organization_id", ["organization_id"]),
        ("ix_dev_releases_work_unit_id", ["work_unit_id"]),
        ("ix_dev_releases_sprint_id", ["sprint_id"]),
        ("ix_dev_releases_version_tag", ["version_tag"]),
        ("ix_dev_releases_environment", ["environment"]),
        ("ix_dev_releases_status", ["status"]),
    ):
        if name not in idx_rel:
            op.create_index(name, "dev_releases", cols)


def downgrade() -> None:
    tables = _tables()
    for name in ("dev_releases", "dev_requirements", "dev_sprints"):
        if name in tables:
            op.drop_table(name)
