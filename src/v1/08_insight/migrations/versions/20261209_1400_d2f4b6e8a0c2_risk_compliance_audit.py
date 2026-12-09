"""M9 enterprise_risks, internal_audits, and audit_observations tables

Revision ID: d2f4b6e8a0c2
Revises: c1e3a5b7d9f0
Create Date: 2026-12-09 14:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "d2f4b6e8a0c2"
down_revision: Union[str, None] = "c1e3a5b7d9f0"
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
    if "compliance_requirements" not in tables:
        op.create_table(
            "compliance_requirements",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("code", sa.String(100), nullable=False),
            sa.Column("framework", sa.String(50), nullable=False),
            sa.Column("requirement", sa.Text(), nullable=False),
            sa.Column("owner_user_id", UUID, nullable=False),
            sa.Column("frequency", sa.String(50), nullable=False, server_default="annual"),
            sa.Column("next_due", sa.Date(), nullable=True),
            sa.Column("status", sa.String(50), nullable=False, server_default="active"),
            sa.UniqueConstraint("organization_id", "code", name="uq_compliance_requirements_org_code"),
        )
    if "compliance_evidence" not in tables:
        op.create_table(
            "compliance_evidence",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("requirement_id", UUID, sa.ForeignKey("compliance_requirements.id", ondelete="CASCADE"), nullable=False),
            sa.Column("period", sa.String(50), nullable=False),
            sa.Column("document_id", UUID, nullable=True),
            sa.Column("status", sa.String(50), nullable=False, server_default="pending"),
            sa.Column("reviewed_by", UUID, nullable=True),
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        )

    if "enterprise_risks" not in tables:
        op.create_table(
            "enterprise_risks",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("risk_key", sa.String(50), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("category", sa.String(50), nullable=False, server_default="operational"),
            sa.Column("likelihood", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("impact", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("inherent_score", sa.Integer(), nullable=False, server_default="9"),
            sa.Column("residual_likelihood", sa.Integer(), nullable=True),
            sa.Column("residual_impact", sa.Integer(), nullable=True),
            sa.Column("mitigation_plan", sa.Text(), nullable=True),
            sa.Column("owner_user_id", UUID, nullable=False),
            sa.Column("review_by", sa.Date(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="open"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "risk_key", name="uq_enterprise_risks_org_key"),
        )
    idx_rk = _indexes("enterprise_risks")
    for name, cols in (
        ("ix_enterprise_risks_organization_id", ["organization_id"]),
        ("ix_enterprise_risks_risk_key", ["risk_key"]),
        ("ix_enterprise_risks_owner_user_id", ["owner_user_id"]),
        ("ix_enterprise_risks_status", ["status"]),
    ):
        if name not in idx_rk:
            op.create_index(name, "enterprise_risks", cols)

    if "internal_audits" not in tables:
        op.create_table(
            "internal_audits",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("audit_no", sa.String(50), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("framework", sa.String(50), nullable=True),
            sa.Column("scope", sa.Text(), nullable=True),
            sa.Column("lead_auditor_id", UUID, nullable=False),
            sa.Column("scheduled_start", sa.Date(), nullable=True),
            sa.Column("scheduled_end", sa.Date(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="planned"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "audit_no", name="uq_internal_audits_org_no"),
        )
    idx_ia = _indexes("internal_audits")
    for name, cols in (
        ("ix_internal_audits_organization_id", ["organization_id"]),
        ("ix_internal_audits_audit_no", ["audit_no"]),
        ("ix_internal_audits_status", ["status"]),
    ):
        if name not in idx_ia:
            op.create_index(name, "internal_audits", cols)

    if "audit_observations" not in tables:
        op.create_table(
            "audit_observations",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("audit_id", UUID, sa.ForeignKey("internal_audits.id", ondelete="CASCADE"), nullable=False),
            sa.Column("requirement_id", UUID, sa.ForeignKey("compliance_requirements.id", ondelete="SET NULL"), nullable=True),
            sa.Column("obs_key", sa.String(50), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("finding", sa.Text(), nullable=False),
            sa.Column("recommendation", sa.Text(), nullable=True),
            sa.Column("severity", sa.String(20), nullable=False, server_default="medium"),
            sa.Column("owner_user_id", UUID, nullable=False),
            sa.Column("due_date", sa.Date(), nullable=True),
            sa.Column("remediation_notes", sa.Text(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="open"),
            sa.Column("verified_by", UUID, nullable=True),
            sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    idx_ao = _indexes("audit_observations")
    for name, cols in (
        ("ix_audit_observations_organization_id", ["organization_id"]),
        ("ix_audit_observations_audit_id", ["audit_id"]),
        ("ix_audit_observations_requirement_id", ["requirement_id"]),
        ("ix_audit_observations_owner_user_id", ["owner_user_id"]),
        ("ix_audit_observations_status", ["status"]),
    ):
        if name not in idx_ao:
            op.create_index(name, "audit_observations", cols)


def downgrade() -> None:
    tables = _tables()
    for name in ("audit_observations", "internal_audits", "enterprise_risks"):
        if name in tables:
            op.drop_table(name)
