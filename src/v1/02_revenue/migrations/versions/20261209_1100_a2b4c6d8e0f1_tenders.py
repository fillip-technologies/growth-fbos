"""M1 tenders, tender_checklist_items, tender_documents, and tender_events tables

Revision ID: a2b4c6d8e0f1
Revises: f1d9c3b5a7e4
Create Date: 2026-12-09 11:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = "a2b4c6d8e0f1"
down_revision: Union[str, None] = "f1d9c3b5a7e4"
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
    if "tenders" not in tables:
        op.create_table(
            "tenders",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("tender_no", sa.String(50), nullable=False),
            sa.Column("reference_no", sa.String(100), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("authority_name", sa.String(255), nullable=False),
            sa.Column("client_id", UUID, sa.ForeignKey("clients.id", ondelete="SET NULL"), nullable=True),
            sa.Column("opportunity_id", UUID, sa.ForeignKey("opportunities.id", ondelete="SET NULL"), nullable=True),
            sa.Column("owner_user_id", UUID, nullable=True),
            sa.Column("currency", sa.String(10), nullable=False, server_default="INR"),
            sa.Column("estimated_value", sa.Numeric(15, 2), nullable=False, server_default="0"),
            sa.Column("tender_fee", sa.Numeric(15, 2), nullable=False, server_default="0"),
            sa.Column("emd_amount", sa.Numeric(15, 2), nullable=False, server_default="0"),
            sa.Column("emd_mode", sa.String(30), nullable=True),
            sa.Column("emd_status", sa.String(30), nullable=False, server_default="pending"),
            sa.Column("emd_reference", sa.String(100), nullable=True),
            sa.Column("emd_paid_at", sa.Date(), nullable=True),
            sa.Column("emd_refunded_at", sa.Date(), nullable=True),
            sa.Column("publish_date", sa.Date(), nullable=True),
            sa.Column("prebid_date", sa.DateTime(), nullable=True),
            sa.Column("submission_deadline", sa.DateTime(), nullable=True),
            sa.Column("eligibility_notes", sa.Text(), nullable=True),
            sa.Column("bid_decision", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("bid_decision_notes", sa.Text(), nullable=True),
            sa.Column("bid_decided_by", UUID, nullable=True),
            sa.Column("bid_decided_at", sa.DateTime(), nullable=True),
            sa.Column("technical_bid_summary", sa.Text(), nullable=True),
            sa.Column("technical_submitted_at", sa.DateTime(), nullable=True),
            sa.Column("financial_bid_amount", sa.Numeric(15, 2), nullable=True),
            sa.Column("financial_submitted_at", sa.DateTime(), nullable=True),
            sa.Column("awarded_value", sa.Numeric(15, 2), nullable=True),
            sa.Column("award_date", sa.Date(), nullable=True),
            sa.Column("loss_reason", sa.Text(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="draft"),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_by_user_id", UUID, nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("organization_id", "tender_no", name="uq_tenders_org_no"),
        )
    idx_t = _indexes("tenders")
    for name, cols in (
        ("ix_tenders_organization_id", ["organization_id"]),
        ("ix_tenders_tender_no", ["tender_no"]),
        ("ix_tenders_reference_no", ["reference_no"]),
        ("ix_tenders_client_id", ["client_id"]),
        ("ix_tenders_opportunity_id", ["opportunity_id"]),
        ("ix_tenders_owner_user_id", ["owner_user_id"]),
        ("ix_tenders_emd_status", ["emd_status"]),
        ("ix_tenders_submission_deadline", ["submission_deadline"]),
        ("ix_tenders_bid_decision", ["bid_decision"]),
        ("ix_tenders_status", ["status"]),
    ):
        if name not in idx_t:
            op.create_index(name, "tenders", cols)

    if "tender_checklist_items" not in tables:
        op.create_table(
            "tender_checklist_items",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("tender_id", UUID, sa.ForeignKey("tenders.id", ondelete="CASCADE"), nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False),
            sa.Column("category", sa.String(40), nullable=False, server_default="eligibility"),
            sa.Column("criterion", sa.String(255), nullable=False),
            sa.Column("met", sa.Boolean(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
        )
    if "ix_tender_checklist_items_tender_id" not in _indexes("tender_checklist_items"):
        op.create_index("ix_tender_checklist_items_tender_id", "tender_checklist_items", ["tender_id"])

    if "tender_documents" not in tables:
        op.create_table(
            "tender_documents",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("tender_id", UUID, sa.ForeignKey("tenders.id", ondelete="CASCADE"), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("section", sa.String(40), nullable=False, server_default="technical"),
            sa.Column("document_id", UUID, nullable=True),
            sa.Column("required", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("submitted", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    idx_td = _indexes("tender_documents")
    if "ix_tender_documents_tender_id" not in idx_td:
        op.create_index("ix_tender_documents_tender_id", "tender_documents", ["tender_id"])
    if "ix_tender_documents_document_id" not in idx_td:
        op.create_index("ix_tender_documents_document_id", "tender_documents", ["document_id"])

    if "tender_events" not in tables:
        op.create_table(
            "tender_events",
            sa.Column("id", UUID, primary_key=True),
            sa.Column("organization_id", UUID, nullable=False),
            sa.Column("tender_id", UUID, sa.ForeignKey("tenders.id", ondelete="CASCADE"), nullable=False),
            sa.Column("event_type", sa.String(50), nullable=False),
            sa.Column("actor_user_id", UUID, nullable=True),
            sa.Column("details", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    idx_te = _indexes("tender_events")
    if "ix_tender_events_organization_id" not in idx_te:
        op.create_index("ix_tender_events_organization_id", "tender_events", ["organization_id"])
    if "ix_tender_events_tender_id" not in idx_te:
        op.create_index("ix_tender_events_tender_id", "tender_events", ["tender_id"])


def downgrade() -> None:
    tables = _tables()
    for name in ("tender_events", "tender_documents", "tender_checklist_items", "tenders"):
        if name in tables:
            op.drop_table(name)
