"""Add prospect source settings, runs and domain candidates; link people to their company prospect.

Also makes the same registered company (country, jurisdiction, registry number) one prospect whatever
source found it. No foreign keys to other tables or services.

Revision ID: b3c4d5e6f7a8
Revises: f1a2b3c4d5e6
Create Date: 2026-12-24 10:00:00.000000+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision: str = "b3c4d5e6f7a8"
down_revision: Union[str, None] = "f1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("prospect_domain_candidates", "prospect_runs", "prospect_source_settings")


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    ]


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names())

    prospect_columns = {column["name"] for column in inspector.get_columns("prospects")}
    prospect_indexes = {index["name"] for index in inspector.get_indexes("prospects")}
    if "parent_prospect_id" not in prospect_columns:
        with op.batch_alter_table("prospects") as batch:
            batch.add_column(sa.Column("parent_prospect_id", UUIDType, nullable=True))
    if "ix_prospects_parent_prospect_id" not in prospect_indexes:
        op.create_index("ix_prospects_parent_prospect_id", "prospects", ["parent_prospect_id"])
    if "uq_prospects_org_registry" not in prospect_indexes:
        op.create_index(
            "uq_prospects_org_registry", "prospects",
            ["organization_id", "country", "jurisdiction", "registry_number"], unique=True,
        )

    if "prospect_source_settings" not in existing:
        op.create_table(
            "prospect_source_settings",
            sa.Column("id", UUIDType, primary_key=True),
            sa.Column("organization_id", UUIDType, nullable=False),
            sa.Column("source", sa.String(30), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("countries", sa.JSON(), nullable=False),
            sa.Column("regions", sa.JSON(), nullable=False),
            sa.Column("industry_keywords", sa.JSON(), nullable=False),
            sa.Column("industry_codes", sa.JSON(), nullable=False),
            sa.Column("tlds", sa.JSON(), nullable=False),
            sa.Column("max_new_per_run", sa.Integer(), nullable=False, server_default="200"),
            sa.Column("monthly_cost", sa.Numeric(12, 2), nullable=True),
            sa.Column("cost_currency", sa.String(3), nullable=True),
            sa.Column("updated_by", UUIDType, nullable=True),
            *_timestamps(),
            sa.UniqueConstraint("organization_id", "source", name="uq_prospect_source_settings_org_source"),
        )
        op.create_index("ix_prospect_source_settings_organization_id", "prospect_source_settings", ["organization_id"])

    if "prospect_runs" not in existing:
        op.create_table(
            "prospect_runs",
            sa.Column("id", UUIDType, primary_key=True),
            sa.Column("organization_id", UUIDType, nullable=False),
            sa.Column("source", sa.String(30), nullable=False),
            sa.Column("country", sa.String(2), nullable=False),
            sa.Column("run_date", sa.Date(), nullable=False),
            sa.Column("sequence", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("running_flag", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(10), nullable=False),
            sa.Column("reason", sa.String(100), nullable=True),
            sa.Column("trigger", sa.String(10), nullable=False),
            sa.Column("started_by", UUIDType, nullable=True),
            sa.Column("window_from", sa.Date(), nullable=False),
            sa.Column("window_to", sa.Date(), nullable=False),
            sa.Column("chain_to", sa.Date(), nullable=False),
            sa.Column("resume_from", sa.Date(), nullable=True),
            sa.Column("resume_to", sa.Date(), nullable=True),
            sa.Column("calls_used", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("found", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("already_known", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("filtered_out", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("takeovers", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("heartbeat_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("organization_id", "source", "country", "run_date", "sequence", name="uq_prospect_runs_day"),
            sa.UniqueConstraint("organization_id", "source", "country", "running_flag", name="uq_prospect_runs_running"),
        )
        op.create_index("ix_prospect_runs_organization_id", "prospect_runs", ["organization_id"])
        op.create_index("ix_prospect_runs_org_started", "prospect_runs", ["organization_id", "started_at"])

    if "prospect_domain_candidates" not in existing:
        op.create_table(
            "prospect_domain_candidates",
            sa.Column("id", UUIDType, primary_key=True),
            sa.Column("organization_id", UUIDType, nullable=False),
            sa.Column("domain", sa.String(255), nullable=False),
            sa.Column("tld", sa.String(50), nullable=False),
            sa.Column("detected_at", sa.DateTime(), nullable=False),
            sa.Column("check_after", sa.DateTime(), nullable=False),
            sa.Column("status", sa.String(10), nullable=False),
            sa.Column("reason", sa.String(100), nullable=True),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("claimed_at", sa.DateTime(), nullable=True),
            sa.Column("last_checked_at", sa.DateTime(), nullable=True),
            sa.Column("prospect_id", UUIDType, nullable=True),
            *_timestamps(),
            sa.UniqueConstraint("organization_id", "domain", name="uq_prospect_domain_candidates_org_domain"),
        )
        op.create_index("ix_prospect_domain_candidates_organization_id", "prospect_domain_candidates", ["organization_id"])
        op.create_index(
            "ix_prospect_domain_candidates_due", "prospect_domain_candidates", ["organization_id", "status", "check_after"]
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names())
    for table in TABLES:
        if table in existing:
            op.drop_table(table)
    prospect_indexes = {index["name"] for index in inspector.get_indexes("prospects")}
    for name in ("uq_prospects_org_registry", "ix_prospects_parent_prospect_id"):
        if name in prospect_indexes:
            op.drop_index(name, table_name="prospects")
    if "parent_prospect_id" in {column["name"] for column in inspector.get_columns("prospects")}:
        with op.batch_alter_table("prospects") as batch:
            batch.drop_column("parent_prospect_id")
