"""Fixed-asset register and depreciation (Money plan phase 8, step 8.8).

Revision ID: b8d2f6e0a4c7
Revises: a7c1e5d9f3b6
"""
from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision = "b8d2f6e0a4c7"
down_revision = "a7c1e5d9f3b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    money = sa.Numeric(14, 2)
    op.create_table(
        "fixed_assets",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("organization_id", UUIDType, nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("account_id", UUIDType, sa.ForeignKey("ledger_accounts.id"), nullable=False),
        sa.Column("cost", money, nullable=False),
        sa.Column("salvage_value", money, nullable=False),
        sa.Column("put_to_use_on", sa.Date(), nullable=False),
        sa.Column("method", sa.String(3), nullable=False),
        sa.Column("rate_percent", sa.Numeric(5, 2), nullable=True),
        sa.Column("life_months", sa.Integer(), nullable=True),
        sa.Column("opening_depreciation", money, nullable=False),
        sa.Column("opening_month", sa.String(7), nullable=True),
        sa.Column("org_unit_id", UUIDType, nullable=True),
        sa.Column("asset_id", UUIDType, nullable=True),
        sa.Column("bill_line_id", UUIDType, nullable=True),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("disposed_on", sa.Date(), nullable=True),
        sa.Column("disposal_proceeds", money, nullable=True),
        sa.Column("created_by", UUIDType, nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("bill_line_id"),
    )
    op.create_index("ix_fixed_assets_org_status", "fixed_assets", ["organization_id", "status"])
    op.create_table(
        "depreciation_runs",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("organization_id", UUIDType, nullable=False),
        sa.Column("asset_id", UUIDType, sa.ForeignKey("fixed_assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("month", sa.String(7), nullable=False),
        sa.Column("amount", money, nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("asset_id", "month", name="uq_depreciation_runs_asset_month"),
    )
    op.create_index("ix_depreciation_runs_organization_id", "depreciation_runs", ["organization_id"])
    with op.batch_alter_table("finance_settings") as batch:
        batch.add_column(sa.Column("auto_depreciation", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    # MariaDB refuses to drop an index a foreign key still needs, so the tables go whole.
    with op.batch_alter_table("finance_settings") as batch:
        batch.drop_column("auto_depreciation")
    op.drop_table("depreciation_runs")
    op.drop_table("fixed_assets")
