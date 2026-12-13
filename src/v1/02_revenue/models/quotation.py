import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, false, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class Quotation(Base):
    __tablename__ = "quotations"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    opportunity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("opportunities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    # Chains to previous revision; null means this is the first revision
    previous_revision_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("quotations.id", ondelete="SET NULL"), nullable=True
    )
    quote_no: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    place_of_supply: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    subtotal: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    discount_total: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    tax_total: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    grand_total: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="draft", index=True)
    approved_request_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # --- Tax engine (finance/tax): taxes per line live in DocumentTaxLine (document_type "quotation").
    tax_registration_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    supply_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    config_revision: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    round_off: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    tax_notes: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    withholding: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    # When it was accepted. (It once held the valid-until date, then the send time: migration b4c8e2f1a9d3.)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    valid_until: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # First time it went to the customer; later emails are quotation_events.
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # The last change request, rejection or withdrawal: what was said, and the reason code if any.
    status_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status_reason: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    # An option among several on the opportunity ("Option A - Basic"); revisions keep it.
    name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    # One per opportunity (kept so by the service): its value is the opportunity's expected value.
    is_main: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # The accepted proposal it was made from, if any.
    proposal_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("proposals.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The PDF the customer got, stored in documents when it was first sent.
    pdf_document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    pdf_version_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class QuotationItem(Base):
    __tablename__ = "quotation_items"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    quotation_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("quotations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    offering_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("offerings.id", ondelete="RESTRICT"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    quantity: Mapped[float] = mapped_column(Numeric(15, 4), nullable=False, default=1)
    unit: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    unit_price: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    discount_pct: Mapped[float] = mapped_column(Numeric(8, 4), nullable=False, default=0)
    gst_rate: Mapped[float] = mapped_column(Numeric(8, 4), nullable=False, default=0)
    net_price: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    billing_model: Mapped[str] = mapped_column(String(50), nullable=False)
    line_total: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    tax_category_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # A recurring line's copy of its offering's selling terms when it was made (billing period,
    # timing, proration, minimum term, notice, fee type, inclusions); None for a one-time line.
    terms: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)


class NegotiationNote(Base):
    __tablename__ = "negotiation_notes"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    quotation_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("quotations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The new quotation revision that resulted from this negotiation round
    resulting_revision_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("quotations.id", ondelete="SET NULL"), nullable=True
    )
    round_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    issued_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    requested_changes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class QuotationEvent(Base):
    """What happened to a quotation, in order: its history on the quotation page."""

    __tablename__ = "quotation_events"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    quotation_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("quotations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # created | submitted | approved | sent | emailed | changes_requested | revised | accepted
    # | rejected | withdrawn | not_chosen | validity_extended
    event: Mapped[str] = mapped_column(String(30), nullable=False)
    actor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # For an email: to / cc / bcc / subject / files; for a revision: the other revision.
    data: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
