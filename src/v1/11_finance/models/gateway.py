"""Per-organization payment gateway credentials (Money plan phase 7, step 7.1)."""
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class PaymentGatewaySettings(Base):
    """One row per (organization, provider). Secrets are Fernet-encrypted and never returned."""

    __tablename__ = "payment_gateway_settings"
    __table_args__ = (
        UniqueConstraint("organization_id", "provider", name="uq_payment_gateway_org_provider"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(30), nullable=False, default="razorpay")
    # Random token embedded in the per-company webhook URL (/webhooks/razorpay/{company_key}).
    company_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    key_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    key_secret_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    webhook_secret_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_tested_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # ok | failed
    last_test_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    last_test_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
