import uuid
from datetime import date, datetime
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, JSON, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class Tender(Base):
    """Government/enterprise tender or formal RFP tracked from discovery to bid/award."""

    __tablename__ = "tenders"
    __table_args__ = (
        UniqueConstraint("organization_id", "tender_no", name="uq_tenders_org_no"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    tender_no: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    reference_no: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    authority_name: Mapped[str] = mapped_column(String(255), nullable=False)
    client_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True, index=True
    )
    opportunity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("opportunities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)

    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    estimated_value: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    tender_fee: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)

    emd_amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    emd_mode: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)  # dd | bg | online | exemption | none
    emd_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="pending", index=True
    )  # not_required | pending | paid | refund_due | refunded | forfeited
    emd_reference: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    emd_paid_at: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    emd_refunded_at: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    publish_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    prebid_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    submission_deadline: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    eligibility_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    bid_decision: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", index=True)  # pending | go | no_go
    bid_decision_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    bid_decided_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    bid_decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    technical_bid_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    technical_submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    financial_bid_amount: Mapped[Optional[float]] = mapped_column(Numeric(15, 2), nullable=True)
    financial_submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    awarded_value: Mapped[Optional[float]] = mapped_column(Numeric(15, 2), nullable=True)
    award_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    loss_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # draft | evaluating | no_bid | preparing | submitted | shortlisted | won | lost | cancelled
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft", index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class TenderChecklistItem(Base):
    """Bid/no-bid qualification and eligibility criterion evaluated before committing to a bid."""

    __tablename__ = "tender_checklist_items"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    tender_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("tenders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str] = mapped_column(String(40), nullable=False, default="eligibility")
    criterion: Mapped[str] = mapped_column(String(255), nullable=False)
    met: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class TenderDocument(Base):
    """Item in a tender's submission document pack, linked to Documents by document_id."""

    __tablename__ = "tender_documents"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    tender_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("tenders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    section: Mapped[str] = mapped_column(String(40), nullable=False, default="technical")
    document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    submitted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class TenderEvent(Base):
    """Immutable audit log of decisions, EMD changes, bid submissions, and award outcomes."""

    __tablename__ = "tender_events"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    tender_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("tenders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    actor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    details: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
