"""M5 governance_policy_versions table (and idempotent governance baseline guard)

Revision ID: c1e3a5b7d9f0
Revises:
Create Date: 2026-12-09 12:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "c1e3a5b7d9f0"
down_revision: Union[str, None] = None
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
    if "governance_policies" not in tables:
        op.create_table(
            "governance_policies",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("code", sa.String(100), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("version_no", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("document_id", UUID, nullable=True),
            sa.Column("effective_from", sa.Date(), nullable=True),
            sa.Column("review_by", sa.Date(), nullable=True),
            sa.Column("owner_user_id", UUID, nullable=False),
            sa.Column("status", sa.String(50), nullable=False, server_default="draft"),
            sa.UniqueConstraint("organization_id", "code", name="uq_governance_policies_org_code"),
        )
    if "policy_acknowledgements" not in tables:
        op.create_table(
            "policy_acknowledgements",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("policy_id", UUID, sa.ForeignKey("governance_policies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", UUID, nullable=False),
            sa.Column("policy_version", sa.Integer(), nullable=False),
            sa.Column("acknowledged_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    if "governance_policy_versions" not in tables:
        op.create_table(
            "governance_policy_versions",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("policy_id", UUID, sa.ForeignKey("governance_policies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("version_no", sa.Integer(), nullable=False),
            sa.Column("kind", sa.String(20), nullable=False, server_default="policy"),
            sa.Column("category", sa.String(100), nullable=True),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("content", sa.Text(), nullable=True),
            sa.Column("document_id", UUID, nullable=True),
            sa.Column("effective_from", sa.Date(), nullable=True),
            sa.Column("review_by", sa.Date(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="draft"),
            sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("published_by", UUID, nullable=True),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("policy_id", "version_no", name="uq_policy_versions_num"),
        )
    idx_pv = _indexes("governance_policy_versions")
    for name, cols in (
        ("ix_governance_policy_versions_policy_id", ["policy_id"]),
        ("ix_governance_policy_versions_document_id", ["document_id"]),
        ("ix_governance_policy_versions_status", ["status"]),
    ):
        if name not in idx_pv:
            op.create_index(name, "governance_policy_versions", cols)


def downgrade() -> None:
    if "governance_policy_versions" in _tables():
        op.drop_table("governance_policy_versions")
