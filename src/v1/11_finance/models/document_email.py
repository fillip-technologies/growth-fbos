"""Emails sent to a customer about an invoice or a statement (Money plan step 7.7).

One row per Idempotency-Key, written as `sending` before the email goes so the same key can't send
twice, then marked `sent` (the mail service accepted it) or `failed` (it may be sent again with the
same key). Only `sent` rows are history: the invoice lists its own, the customer page lists them all.
"""
import uuid
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class DocumentEmail(Base):
    __tablename__ = "document_emails"
    __table_args__ = (
        Index("ix_document_emails_org_invoice", "organization_id", "invoice_id"),
        Index("ix_document_emails_org_customer", "organization_id", "customer_id"),
        Index("uq_document_emails_org_key", "organization_id", "idempotency_key", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    # invoice | statement
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    invoice_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, ForeignKey("invoices.id"), nullable=True)
    # The statement's period and currency (kind = statement).
    period_from: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    period_to: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    currency: Mapped[Optional[str]] = mapped_column(String(3), nullable=True)
    to_addresses: Mapped[list] = mapped_column(JSON, nullable=False)
    cc_addresses: Mapped[list] = mapped_column(JSON, nullable=False)
    bcc_addresses: Mapped[list] = mapped_column(JSON, nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    attachments: Mapped[list] = mapped_column(JSON, nullable=False)
    portal_url_included: Mapped[bool] = mapped_column(nullable=False, default=False)
    pay_link_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    from_address: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    from_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    message_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # staff | reminder (step 7.8)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="staff")
    # sending | sent | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="sending", server_default="sent")
    # Null on emails sent before keys were stored.
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    sent_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
