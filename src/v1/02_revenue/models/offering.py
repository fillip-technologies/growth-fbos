import uuid
from typing import Optional

from sqlalchemy import JSON, Boolean, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class Offering(Base):
    __tablename__ = "offerings"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    # vertical_id references identity service — no DB-level FK across services
    vertical_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    sac_code: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # Legacy: a GST percentage as text ("18", "GST18"). Used only while tax_category_code is unset.
    gst_code: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # The tax category (a `category` entry of the organization's tax configuration).
    tax_category_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    unit: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    billing_model: Mapped[str] = mapped_column(String(50), nullable=False)
    list_price: Mapped[Optional[float]] = mapped_column(Numeric(15, 2), nullable=True)
    default_work_template_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # What a won contract for it is delivered as: a delivery project, a client service, or
    # neither (the default). The contract page offers the matching next step.
    fulfilment: Mapped[str] = mapped_column(String(20), nullable=False, default="none", server_default="none")
    # What kind of business the offering is: hardware, software, services, amc, training or other.
    product_line: Mapped[Optional[str]] = mapped_column(String(30), nullable=True, index=True)
    # Whether onboarding asks for an AMC when this offering is sold: none, optional, or required.
    amc_requirement: Mapped[str] = mapped_column(String(10), nullable=False, default="none", server_default="none")
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="active")

    # Selling terms of an ongoing (recurring) offering; defaults for the quotations and contracts
    # that sell it, which copy them (a change applies to new quotations only). Null when one-time.
    # How often the fee repeats: month / quarter / year.
    billing_period: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # Billed at the start of the period (advance) or after it (arrears).
    bill_timing: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # A part first period is billed for the days it covers.
    prorate_first_period: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    minimum_term_periods: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    notice_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # fixed (the list price), percent_of_spend (fee_percent of the client's spend, at least
    # minimum_fee) or spend_rebill (the spend itself, billed on).
    fee_type: Mapped[str] = mapped_column(String(20), nullable=False, default="fixed", server_default="fixed")
    fee_percent: Mapped[Optional[float]] = mapped_column(Numeric(5, 2), nullable=True)
    minimum_fee: Mapped[Optional[float]] = mapped_column(Numeric(15, 2), nullable=True)
    # What one period includes: [{"label", "quantity", "task_key"}]. `task_key` names the repeating
    # task of the offering's template that delivers it (then counted per month); without one it is
    # only printed.
    inclusions: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
