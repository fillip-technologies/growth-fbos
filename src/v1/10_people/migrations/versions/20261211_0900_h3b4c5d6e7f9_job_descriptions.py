"""job descriptions: versioned job descriptions, acceptances, the company switch, and the links to them

Revision ID: h3b4c5d6e7f9
Revises: g2a3b4c5d6e8
Create Date: 2026-12-11 09:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "h3b4c5d6e7f9"
down_revision: Union[str, None] = "g2a3b4c5d6e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _exists(table: str, column: str | None = None) -> bool:
    """
    Whether the table (or the column) is already there. People creates missing tables when it starts
    (`create_all`), so a table this migration would create may exist already, with its indexes; a
    column on an existing table cannot be.
    """
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return column is None or column in {c["name"] for c in inspector.get_columns(table)}


def _add_column(table: str, column: sa.Column) -> None:
    if not _exists(table, column.name):
        op.add_column(table, column)


def upgrade() -> None:
    if not _exists("job_descriptions"):
        _create_job_descriptions()
    if not _exists("job_description_acknowledgements"):
        _create_job_description_acknowledgements()
    if not _exists("people_settings"):
        _create_people_settings()

    _add_column("job_profiles", sa.Column("default_role_codes", sa.JSON(), nullable=True))
    _add_column("worker_posts", sa.Column("job_profile_id", UUID, nullable=True))
    _add_column("worker_posts", sa.Column("job_description_id", UUID, nullable=True))
    indexes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("worker_posts")}
    if "ix_worker_posts_job_profile_id" not in indexes:
        op.create_index("ix_worker_posts_job_profile_id", "worker_posts", ["job_profile_id"], unique=False)
    _add_column("job_requisitions", sa.Column("job_description_id", UUID, nullable=True))


def _create_job_descriptions() -> None:
    op.create_table(
        "job_descriptions",
        sa.Column("id", UUID, nullable=False),
        sa.Column("organization_id", UUID, nullable=False),
        sa.Column("job_profile_id", UUID, nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=True),
        sa.Column("responsibilities", sa.JSON(), nullable=False),
        sa.Column("requirements", sa.JSON(), nullable=False),
        sa.Column("reports_to_job_profile_id", UUID, nullable=True),
        sa.Column("working_conditions", sa.Text(), nullable=True),
        sa.Column("change_note", sa.Text(), nullable=True),
        sa.Column("needs_reacceptance", sa.Boolean(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_by", UUID, nullable=True),
        sa.Column("created_by", UUID, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["job_profile_id"], ["job_profiles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["reports_to_job_profile_id"], ["job_profiles.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("job_profile_id", "version", name="uq_job_descriptions_profile_version"),
    )
    op.create_index(op.f("ix_job_descriptions_organization_id"), "job_descriptions", ["organization_id"], unique=False)
    op.create_index(op.f("ix_job_descriptions_job_profile_id"), "job_descriptions", ["job_profile_id"], unique=False)
    op.create_index(op.f("ix_job_descriptions_status"), "job_descriptions", ["status"], unique=False)


def _create_job_description_acknowledgements() -> None:
    op.create_table(
        "job_description_acknowledgements",
        sa.Column("id", UUID, nullable=False),
        sa.Column("organization_id", UUID, nullable=False),
        sa.Column("worker_id", UUID, nullable=False),
        sa.Column("job_description_id", UUID, nullable=False),
        sa.Column("job_profile_id", UUID, nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("user_id", UUID, nullable=True),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["job_description_id"], ["job_descriptions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("worker_id", "job_description_id", name="uq_jd_acks_worker_version"),
    )
    for column in ("organization_id", "worker_id", "job_description_id", "job_profile_id"):
        op.create_index(
            op.f(f"ix_job_description_acknowledgements_{column}"), "job_description_acknowledgements", [column], unique=False
        )


def _create_people_settings() -> None:
    op.create_table(
        "people_settings",
        sa.Column("organization_id", UUID, nullable=False),
        sa.Column("job_descriptions_enabled", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("job_description_acceptance", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_by", UUID, nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("organization_id"),
    )


def downgrade() -> None:
    with op.batch_alter_table("job_requisitions") as batch:
        batch.drop_column("job_description_id")
    with op.batch_alter_table("worker_posts") as batch:
        batch.drop_index("ix_worker_posts_job_profile_id")
        batch.drop_column("job_description_id")
        batch.drop_column("job_profile_id")
    with op.batch_alter_table("job_profiles") as batch:
        batch.drop_column("default_role_codes")
    op.drop_table("people_settings")
    # Dropping a table drops its indexes; dropping them first would fail on MySQL where a foreign key uses them.
    op.drop_table("job_description_acknowledgements")
    op.drop_table("job_descriptions")
