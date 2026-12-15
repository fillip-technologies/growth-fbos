import uuid
from datetime import date, datetime
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class Contract(Base):
    __tablename__ = "contracts"
    __table_args__ = (UniqueConstraint("organization_id", "contract_no", name="uq_contracts_org_contract_no"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    client_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    accepted_quotation_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("quotations.id", ondelete="SET NULL"), nullable=True
    )
    opportunity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("opportunities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    deal_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("deals.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Self-reference for amendments/child contracts
    parent_contract_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("contracts.id", ondelete="SET NULL"), nullable=True
    )
    contract_no: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    contract_type: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="draft", index=True)
    sla_tier: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    total_value: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    payment_terms_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sla_fee: Mapped[Optional[float]] = mapped_column(Numeric(15, 2), nullable=True)
    coverage: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gst_fee: Mapped[Optional[float]] = mapped_column(Numeric(15, 2), nullable=True)
    signed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    signed_document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # "End retainer" (B7): the day notice was given and why; `end_date` is when it ends.
    notice_given_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    end_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The customer's purchase order / work order (B4, sale → project): copied onto its invoices.
    customer_po_number: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    customer_po_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class ContractTerm(Base):
    """Line items of a contract — what is being delivered and at what price."""

    __tablename__ = "contract_terms"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    offering_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("offerings.id", ondelete="RESTRICT"), nullable=False
    )
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    quantity: Mapped[float] = mapped_column(Numeric(15, 4), nullable=False, default=1)
    unit_price: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    billing_model: Mapped[str] = mapped_column(String(50), nullable=False)
    billing_frequency: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)


class ContractPaymentTerm(Base):
    """Payment schedule milestones for a contract."""

    __tablename__ = "contract_payment_terms"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    trigger_type: Mapped[str] = mapped_column(String(50), nullable=False)
    milestone_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    amount: Mapped[Optional[float]] = mapped_column(Numeric(15, 2), nullable=True)
    percent: Mapped[Optional[float]] = mapped_column(Numeric(8, 4), nullable=True)
    end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # A recurring fee changed from a date (B7) runs from it; null: from the contract's start.
    start_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    due_offset_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # A recurring term ("recurring"): `amount` every calendar period (month / quarter / year) for as
    # long as the contract runs, billed at the period's start (advance) or after it (arrears); a
    # part period is billed for its days unless `prorate` is false.
    billing_period: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    bill_timing: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    prorate: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    # A recurring term made for a quotation line (O3): that line is what it bills.
    quotation_line_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # What a recurring term bills (B4): its fixed `amount` (fixed), the ad spend we paid in the
    # period (spend_rebill), or `fee_percent` of all ad spend in it, at least `minimum_fee`
    # (percent_of_spend). Spend is that of campaigns on the contract's projects (Q-R21).
    fee_type: Mapped[str] = mapped_column(String(20), nullable=False, default="fixed", server_default="fixed")
    fee_percent: Mapped[Optional[float]] = mapped_column(Numeric(8, 4), nullable=True)
    minimum_fee: Mapped[Optional[float]] = mapped_column(Numeric(15, 2), nullable=True)
