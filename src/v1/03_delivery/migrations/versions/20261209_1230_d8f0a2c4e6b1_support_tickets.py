"""M6 support_sla_policies, support_tickets, and support_ticket_comments tables

Revision ID: d8f0a2c4e6b1
Revises: c9e2a4b6d8f0
Create Date: 2026-12-09 12:30:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types

revision: str = "d8f0a2c4e6b1"
down_revision: Union[str, None] = "c9e2a4b6d8f0"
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
    if "support_sla_policies" not in tables:
        op.create_table(
            "support_sla_policies",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("priority", sa.String(20), nullable=False),
            sa.Column("response_hours", sa.Integer(), nullable=False),
            sa.Column("resolution_hours", sa.Integer(), nullable=False),
            sa.Column("escalate_to_user_id", UUID, nullable=True),
            sa.UniqueConstraint("organization_id", "priority", name="uq_support_sla_org_priority"),
        )
    if "ix_support_sla_policies_organization_id" not in _indexes("support_sla_policies"):
        op.create_index("ix_support_sla_policies_organization_id", "support_sla_policies", ["organization_id"])

    if "support_tickets" not in tables:
        op.create_table(
            "support_tickets",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("ticket_no", sa.String(50), nullable=False),
            sa.Column("subject", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("client_id", UUID, nullable=True),
            sa.Column("contact_email", sa.String(255), nullable=True),
            sa.Column("work_unit_id", UUID, sa.ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True),
            sa.Column("fixly_visit_id", UUID, nullable=True),
            sa.Column("assigned_unit_id", UUID, nullable=True),
            sa.Column("assignee_user_id", UUID, nullable=True),
            sa.Column("requester_user_id", UUID, nullable=True),
            sa.Column("category", sa.String(50), nullable=False, server_default="general"),
            sa.Column("priority", sa.String(20), nullable=False, server_default="medium"),
            sa.Column("status", sa.String(30), nullable=False, server_default="open"),
            sa.Column("sla_response_due_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("sla_resolution_due_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("first_responded_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("verified_by_customer_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("verified_by_name", sa.String(150), nullable=True),
            sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("escalation_level", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("csat_rating", sa.Integer(), nullable=True),
            sa.Column("csat_comment", sa.Text(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_by", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "ticket_no", name="uq_support_tickets_org_no"),
        )
    idx_st = _indexes("support_tickets")
    for name, cols in (
        ("ix_support_tickets_organization_id", ["organization_id"]),
        ("ix_support_tickets_ticket_no", ["ticket_no"]),
        ("ix_support_tickets_client_id", ["client_id"]),
        ("ix_support_tickets_work_unit_id", ["work_unit_id"]),
        ("ix_support_tickets_fixly_visit_id", ["fixly_visit_id"]),
        ("ix_support_tickets_assigned_unit_id", ["assigned_unit_id"]),
        ("ix_support_tickets_assignee_user_id", ["assignee_user_id"]),
        ("ix_support_tickets_requester_user_id", ["requester_user_id"]),
        ("ix_support_tickets_priority", ["priority"]),
        ("ix_support_tickets_status", ["status"]),
    ):
        if name not in idx_st:
            op.create_index(name, "support_tickets", cols)

    if "support_ticket_comments" not in tables:
        op.create_table(
            "support_ticket_comments",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("ticket_id", UUID, sa.ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False),
            sa.Column("author_user_id", UUID, nullable=True),
            sa.Column("author_name", sa.String(150), nullable=True),
            sa.Column("is_internal", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    if "ix_support_ticket_comments_ticket_id" not in _indexes("support_ticket_comments"):
        op.create_index("ix_support_ticket_comments_ticket_id", "support_ticket_comments", ["ticket_id"])


def downgrade() -> None:
    tables = _tables()
    for name in ("support_ticket_comments", "support_tickets", "support_sla_policies"):
        if name in tables:
            op.drop_table(name)
