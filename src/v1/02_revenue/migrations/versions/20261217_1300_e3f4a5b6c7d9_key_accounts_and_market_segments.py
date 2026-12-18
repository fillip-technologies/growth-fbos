"""Add market_segments, account_plans, account_reviews, key account & segment columns, and opportunities.updated_at.

Revision ID: e3f4a5b6c7d9
Revises: d2e3f4a5b6c8
Create Date: 2026-12-17 13:00:00.000000+00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "e3f4a5b6c7d9"
down_revision: Union[str, None] = "d2e3f4a5b6c8"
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

    if "market_segments" not in tables:
        op.create_table(
            "market_segments",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("code", sa.String(100), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("archived", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("organization_id", "code", name="uq_market_segments_org_code"),
        )
    ms_idx = _indexes("market_segments")
    for name, cols in (
        ("ix_market_segments_organization_id", ["organization_id"]),
        ("ix_market_segments_code", ["code"]),
    ):
        if name not in ms_idx:
            op.create_index(name, "market_segments", cols)

    if "account_plans" not in tables:
        op.create_table(
            "account_plans",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("client_id", UUID, sa.ForeignKey("clients.id", ondelete="CASCADE"), nullable=False),
            sa.Column("period_label", sa.String(100), nullable=False),
            sa.Column("objectives", sa.Text(), nullable=True),
            sa.Column("revenue_target_amount", sa.Numeric(15, 2), nullable=True),
            sa.Column("revenue_target_currency", sa.String(10), nullable=True),
            sa.Column("opportunities_to_grow", sa.Text(), nullable=True),
            sa.Column("risks", sa.Text(), nullable=True),
            sa.Column("relationship_notes", sa.Text(), nullable=True),
            sa.Column("next_review_on", sa.Date(), nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_by", UUID, nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("client_id", "period_label", name="uq_account_plans_client_period"),
        )
    ap_idx = _indexes("account_plans")
    for name, cols in (
        ("ix_account_plans_organization_id", ["organization_id"]),
        ("ix_account_plans_client_id", ["client_id"]),
    ):
        if name not in ap_idx:
            op.create_index(name, "account_plans", cols)

    if "account_reviews" not in tables:
        op.create_table(
            "account_reviews",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("account_plan_id", UUID, sa.ForeignKey("account_plans.id", ondelete="CASCADE"), nullable=False),
            sa.Column("reviewed_on", sa.Date(), nullable=False),
            sa.Column("notes", sa.Text(), nullable=False),
            sa.Column("reviewer_user_id", UUID, nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
    ar_idx = _indexes("account_reviews")
    for name, cols in (
        ("ix_account_reviews_organization_id", ["organization_id"]),
        ("ix_account_reviews_account_plan_id", ["account_plan_id"]),
    ):
        if name not in ar_idx:
            op.create_index(name, "account_reviews", cols)

    client_cols = _columns("clients")
    client_idx = _indexes("clients")
    client_fks = _fks("clients")
    if (
        "is_key_account" not in client_cols
        or "account_manager_user_id" not in client_cols
        or "market_segment_id" not in client_cols
        or "fk_clients_market_segment_id" not in client_fks
    ):
        with op.batch_alter_table("clients") as batch:
            if "is_key_account" not in client_cols:
                batch.add_column(sa.Column("is_key_account", sa.Boolean(), nullable=False, server_default=sa.false()))
            if "account_manager_user_id" not in client_cols:
                batch.add_column(sa.Column("account_manager_user_id", UUID, nullable=True))
            if "market_segment_id" not in client_cols:
                batch.add_column(sa.Column("market_segment_id", UUID, nullable=True))
            if "fk_clients_market_segment_id" not in client_fks:
                batch.create_foreign_key(
                    "fk_clients_market_segment_id",
                    "market_segments",
                    ["market_segment_id"],
                    ["id"],
                    ondelete="SET NULL",
                )
            if "ix_clients_is_key_account" not in client_idx:
                batch.create_index("ix_clients_is_key_account", ["is_key_account"])
            if "ix_clients_account_manager_user_id" not in client_idx:
                batch.create_index("ix_clients_account_manager_user_id", ["account_manager_user_id"])
            if "ix_clients_market_segment_id" not in client_idx:
                batch.create_index("ix_clients_market_segment_id", ["market_segment_id"])

    lead_cols = _columns("leads")
    lead_idx = _indexes("leads")
    lead_fks = _fks("leads")
    if (
        "market_segment_id" not in lead_cols
        or "fk_leads_market_segment_id" not in lead_fks
        or "ix_leads_market_segment_id" not in lead_idx
    ):
        with op.batch_alter_table("leads") as batch:
            if "market_segment_id" not in lead_cols:
                batch.add_column(sa.Column("market_segment_id", UUID, nullable=True))
            if "fk_leads_market_segment_id" not in lead_fks:
                batch.create_foreign_key(
                    "fk_leads_market_segment_id",
                    "market_segments",
                    ["market_segment_id"],
                    ["id"],
                    ondelete="SET NULL",
                )
            if "ix_leads_market_segment_id" not in lead_idx:
                batch.create_index("ix_leads_market_segment_id", ["market_segment_id"])

    opp_cols = _columns("opportunities")
    if "updated_at" not in opp_cols:
        op.add_column("opportunities", sa.Column("updated_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    if "opportunities" in _tables() and "updated_at" in _columns("opportunities"):
        with op.batch_alter_table("opportunities") as batch:
            batch.drop_column("updated_at")

    if "leads" in _tables() and "market_segment_id" in _columns("leads"):
        with op.batch_alter_table("leads") as batch:
            if "fk_leads_market_segment_id" in _fks("leads"):
                batch.drop_constraint("fk_leads_market_segment_id", type_="foreignkey")
            if "ix_leads_market_segment_id" in _indexes("leads"):
                batch.drop_index("ix_leads_market_segment_id")
            batch.drop_column("market_segment_id")

    if "clients" in _tables():
        c_cols = _columns("clients")
        c_idx = _indexes("clients")
        c_fks = _fks("clients")
        if any(col in c_cols for col in ("is_key_account", "account_manager_user_id", "market_segment_id")):
            with op.batch_alter_table("clients") as batch:
                if "fk_clients_market_segment_id" in c_fks:
                    batch.drop_constraint("fk_clients_market_segment_id", type_="foreignkey")
                for idx_name in (
                    "ix_clients_market_segment_id",
                    "ix_clients_account_manager_user_id",
                    "ix_clients_is_key_account",
                ):
                    if idx_name in c_idx:
                        batch.drop_index(idx_name)
                for col_name in ("market_segment_id", "account_manager_user_id", "is_key_account"):
                    if col_name in c_cols:
                        batch.drop_column(col_name)

    tables = _tables()
    for tbl in ("account_reviews", "account_plans", "market_segments"):
        if tbl in tables:
            op.drop_table(tbl)
