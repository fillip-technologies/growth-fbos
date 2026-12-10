"""Add ad_campaigns, ad_campaign_daily, ad_campaign_imports, ad_campaign_import_rows,
leads.campaign_id, and finance_settings.ad_campaign_approval_limit (AD-1 / W3).

Revision ID: d9e4f5a6b7c8
Revises: c8d3e4f5a6b7
Create Date: 2026-12-10 18:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "d9e4f5a6b7c8"
down_revision: Union[str, None] = "c8d3e4f5a6b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = database.types.UUIDType(length=36)


def _insp():
    return sa.inspect(op.get_bind())


def _tables() -> set[str]:
    return set(_insp().get_table_names())


def _columns(table: str) -> set[str]:
    return {c["name"] for c in _insp().get_columns(table)}


def _indexes(table: str) -> set[str]:
    return {i["name"] for i in _insp().get_indexes(table)}


def _fks(table: str) -> set[str]:
    return {fk["name"] for fk in _insp().get_foreign_keys(table) if fk.get("name")}


def upgrade() -> None:
    tables = _tables()
    if "ad_campaigns" not in tables:
        op.create_table(
            "ad_campaigns",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("campaign_no", sa.String(50), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("platform", sa.String(30), nullable=False),
            sa.Column("objective", sa.String(30), nullable=False, server_default="leads"),
            sa.Column("for_whom", sa.String(20), nullable=False, server_default="company"),
            sa.Column("client_id", UUID, sa.ForeignKey("clients.id", ondelete="SET NULL"), nullable=True),
            sa.Column("project_id", UUID, nullable=True),
            sa.Column("client_service_id", UUID, sa.ForeignKey("client_services.id", ondelete="SET NULL"), nullable=True),
            sa.Column("ad_account_id", sa.String(120), nullable=True),
            sa.Column("budget_type", sa.String(20), nullable=False, server_default="monthly"),
            sa.Column("budget_amount", sa.Numeric(15, 2), nullable=False, server_default="0"),
            sa.Column("approved_budget_amount", sa.Numeric(15, 2), nullable=True),
            sa.Column("currency", sa.String(10), nullable=False, server_default="INR"),
            sa.Column("start_date", sa.Date(), nullable=True),
            sa.Column("end_date", sa.Date(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="draft"),
            sa.Column("owner_user_id", UUID, nullable=True),
            sa.Column("team_unit_id", UUID, nullable=True),
            sa.Column("landing_page_url", sa.String(1000), nullable=True),
            sa.Column("utm_campaign", sa.String(255), nullable=True),
            sa.Column("checklist", sa.JSON(), nullable=True),
            sa.Column("recurring_rule_ids", sa.JSON(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_by_user_id", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "campaign_no", name="uq_ad_campaigns_org_no"),
        )
    idx_c = _indexes("ad_campaigns")
    for name, cols in (
        ("ix_ad_campaigns_organization_id", ["organization_id"]),
        ("ix_ad_campaigns_campaign_no", ["campaign_no"]),
        ("ix_ad_campaigns_platform", ["platform"]),
        ("ix_ad_campaigns_client_id", ["client_id"]),
        ("ix_ad_campaigns_project_id", ["project_id"]),
        ("ix_ad_campaigns_client_service_id", ["client_service_id"]),
        ("ix_ad_campaigns_status", ["status"]),
        ("ix_ad_campaigns_owner_user_id", ["owner_user_id"]),
        ("ix_ad_campaigns_utm_campaign", ["utm_campaign"]),
    ):
        if name not in idx_c:
            op.create_index(name, "ad_campaigns", cols)

    if "ad_campaign_daily" not in tables:
        op.create_table(
            "ad_campaign_daily",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("campaign_id", UUID, sa.ForeignKey("ad_campaigns.id", ondelete="CASCADE"), nullable=False),
            sa.Column("metric_date", sa.Date(), nullable=False),
            sa.Column("spend", sa.Numeric(15, 2), nullable=False, server_default="0"),
            sa.Column("impressions", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("clicks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("leads_reported", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("conversions", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("source", sa.String(20), nullable=False, server_default="manual"),
            sa.Column("created_by_user_id", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "campaign_id", "metric_date", name="uq_ad_campaign_daily_org_camp_date"),
        )
    idx_d = _indexes("ad_campaign_daily")
    for name, cols in (
        ("ix_ad_campaign_daily_organization_id", ["organization_id"]),
        ("ix_ad_campaign_daily_campaign_id", ["campaign_id"]),
        ("ix_ad_campaign_daily_metric_date", ["metric_date"]),
    ):
        if name not in idx_d:
            op.create_index(name, "ad_campaign_daily", cols)

    if "ad_campaign_imports" not in tables:
        op.create_table(
            "ad_campaign_imports",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("campaign_id", UUID, sa.ForeignKey("ad_campaigns.id", ondelete="SET NULL"), nullable=True),
            sa.Column("file_name", sa.String(255), nullable=False),
            sa.Column("platform_hint", sa.String(20), nullable=False, server_default="auto"),
            sa.Column("status", sa.String(20), nullable=False, server_default="checking"),
            sa.Column("total_rows", sa.Integer(), nullable=False),
            sa.Column("overwrite_existing", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("skipped", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failure", sa.Text(), nullable=True),
            sa.Column("started_by", UUID, nullable=False),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        )
    idx_i = _indexes("ad_campaign_imports")
    for name, cols in (
        ("ix_ad_campaign_imports_organization_id", ["organization_id"]),
        ("ix_ad_campaign_imports_campaign_id", ["campaign_id"]),
        ("ix_ad_campaign_imports_status", ["status"]),
    ):
        if name not in idx_i:
            op.create_index(name, "ad_campaign_imports", cols)

    if "ad_campaign_import_rows" not in tables:
        op.create_table(
            "ad_campaign_import_rows",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("import_id", UUID, sa.ForeignKey("ad_campaign_imports.id", ondelete="CASCADE"), nullable=False),
            sa.Column("row_no", sa.Integer(), nullable=False),
            sa.Column("data", sa.JSON(), nullable=False),
            sa.Column("errors", sa.JSON(), nullable=False),
            sa.Column("warnings", sa.JSON(), nullable=False),
            sa.Column("action", sa.String(10), nullable=False),
            sa.Column("outcome", sa.String(10), nullable=True),
            sa.Column("daily_id", UUID, nullable=True),
            sa.UniqueConstraint("import_id", "row_no", name="uq_ad_campaign_import_rows_row"),
        )
    idx_r = _indexes("ad_campaign_import_rows")
    if "ix_ad_campaign_import_rows_import_id" not in idx_r:
        op.create_index("ix_ad_campaign_import_rows_import_id", "ad_campaign_import_rows", ["import_id"])

    lead_cols = _columns("leads")
    lead_idx = _indexes("leads")
    lead_fks = _fks("leads")
    if "campaign_id" not in lead_cols or "fk_leads_campaign_id" not in lead_fks or "ix_leads_campaign_id" not in lead_idx:
        with op.batch_alter_table("leads") as batch:
            if "campaign_id" not in lead_cols:
                batch.add_column(sa.Column("campaign_id", UUID, nullable=True))
            if "fk_leads_campaign_id" not in lead_fks:
                batch.create_foreign_key(
                    "fk_leads_campaign_id", "ad_campaigns", ["campaign_id"], ["id"], ondelete="SET NULL"
                )
            if "ix_leads_campaign_id" not in lead_idx:
                batch.create_index("ix_leads_campaign_id", ["campaign_id"])

    fs_cols = _columns("finance_settings")
    if "ad_campaign_approval_limit" not in fs_cols:
        op.add_column("finance_settings", sa.Column("ad_campaign_approval_limit", sa.Numeric(15, 2), nullable=True))


def downgrade() -> None:
    if "finance_settings" in _tables() and "ad_campaign_approval_limit" in _columns("finance_settings"):
        with op.batch_alter_table("finance_settings") as batch:
            batch.drop_column("ad_campaign_approval_limit")

    if "leads" in _tables() and "campaign_id" in _columns("leads"):
        with op.batch_alter_table("leads") as batch:
            if "fk_leads_campaign_id" in _fks("leads"):
                batch.drop_constraint("fk_leads_campaign_id", type_="foreignkey")
            if "ix_leads_campaign_id" in _indexes("leads"):
                batch.drop_index("ix_leads_campaign_id")
            batch.drop_column("campaign_id")

    tables = _tables()
    for tbl in ("ad_campaign_import_rows", "ad_campaign_imports", "ad_campaign_daily", "ad_campaigns"):
        if tbl in tables:
            op.drop_table(tbl)
