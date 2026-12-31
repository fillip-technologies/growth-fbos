"""
Vendors (Money plan phase 4, D3, P4-a, P4-b, P4-m).

Money is the one owner of the company's vendor list. Assets' `vendors` and Revenue's
`service_providers` are read-only copies with the same ids, kept in step by Money's outbox.
"""
from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Vendor(Base):
    __tablename__ = "vendors"
    __table_args__ = (
        UniqueConstraint("organization_id", "code", name="uq_vendors_org_code"),
        UniqueConstraint("organization_id", "name", name="uq_vendors_org_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    vendor_type: Mapped[str] = mapped_column(String(50), nullable=False, default="supplier")
    gstin: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    state_code: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    pan: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    has_pan: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    default_tds_section: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    deductee_type: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    is_msme: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    udyam_no: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    payment_terms_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    contact_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    address: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    website: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    ifsc: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    bank_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    account_holder_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    account_number_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    account_last4: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    @property
    def has_account_number(self) -> bool:
        return bool(self.account_number_encrypted)
