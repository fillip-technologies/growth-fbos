"""Drop client_services after moving to Money subscriptions (Money plan phase 5, step 5.11).

DEPLOY ORDER: deploy AFTER `11_finance/copy_client_services.py --apply` has run on live.
Refuses to drop while `client_services` has rows unless `REVENUE_CLIENT_SERVICES_COPIED=1` is set
(same guard style as phase 2 drop `d9e0f1a2b3c4`).

Revision ID: e0f1a2b3c4d5
Revises: d9e0f1a2b3c4
Create Date: 2026-12-21 20:00:00.000000+00:00
"""
import os
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from database.types import UUIDType

revision: str = "e0f1a2b3c4d5"
down_revision: Union[str, None] = "d9e0f1a2b3c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COPIED_ENV = "REVENUE_CLIENT_SERVICES_COPIED"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    if "client_services" not in existing:
        return

    count = int(bind.execute(sa.select(sa.func.count()).select_from(sa.table("client_services"))).scalar_one() or 0)
    if count > 0 and os.environ.get(COPIED_ENV) != "1":
        raise RuntimeError(
            f"Refusing to drop client_services ({count} rows): run 11_finance/copy_client_services.py --apply, "
            f"verify the report shows every row in Money, then set {COPIED_ENV}=1 for this deploy"
        )

    if "ad_campaigns" in existing:
        fks = [
            fk for fk in inspector.get_foreign_keys("ad_campaigns")
            if fk.get("referred_table") == "client_services"
        ]
        if fks:
            with op.batch_alter_table("ad_campaigns") as batch:
                for fk in fks:
                    if fk.get("name"):
                        batch.drop_constraint(fk["name"], type_="foreignkey")
    op.drop_table("client_services")


def downgrade() -> None:
    op.create_table(
        "client_services",
        sa.Column("id", UUIDType(), nullable=False, primary_key=True),
        sa.Column("organization_id", UUIDType(), nullable=False),
        sa.Column("client_id", UUIDType(), nullable=False),
        sa.Column("provider_id", UUIDType(), nullable=False),
        sa.Column("category_id", UUIDType(), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("reference_no", sa.String(length=255), nullable=True),
        sa.Column("managed_by", sa.String(length=20), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("renewal_date", sa.Date(), nullable=True),
        sa.Column("auto_renew", sa.Boolean(), nullable=False),
        sa.Column("renewal_reminded_for", sa.Date(), nullable=True),
        sa.Column("cost", sa.Numeric(precision=15, scale=2), nullable=True),
        sa.Column("price", sa.Numeric(precision=15, scale=2), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("billing_cycle", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("attributes", sa.JSON(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["provider_id"], ["service_providers.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["category_id"], ["service_categories.id"], ondelete="SET NULL"),
    )
    op.create_index("ix_client_services_organization_id", "client_services", ["organization_id"], unique=False)
    op.create_index("ix_client_services_client_id", "client_services", ["client_id"], unique=False)
    op.create_index("ix_client_services_provider_id", "client_services", ["provider_id"], unique=False)
    op.create_index("ix_client_services_category_id", "client_services", ["category_id"], unique=False)
    op.create_index("ix_client_services_renewal_date", "client_services", ["renewal_date"], unique=False)
    op.create_index("ix_client_services_status", "client_services", ["status"], unique=False)
